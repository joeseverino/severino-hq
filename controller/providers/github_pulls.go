package providers

import (
	"cmp"
	"context"
	"fmt"
	"maps"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What GitHub says of each open pull request beyond its REST listing: whether
// it can merge, where its review stands, every check on its head, commit
// statuses among them, and the files it changes, asked in one GraphQL query per
// repository. GraphQL spends its own points budget, not the installation's REST
// requests: two connections of 100 under each of 30 pull requests cost one point
// (https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api),
// where the REST API spends a request for each head's check runs and two for its files.

// githubPullStatesRead is what the query, and a merge's, reads: Contents for
// the files and the default branch, and a commit status needs a permission of
// its own, so they run under a token of their own and are refused alone where
// the installation lacks one.
var githubPullStatesRead = githubapi.AppPermissions{
	Metadata:     githubapi.AppPermissionsMetadataRead,
	Contents:     githubapi.AppPermissionsContentsRead,
	PullRequests: githubapi.AppPermissionsPullRequestsRead,
	Checks:       githubapi.AppPermissionsChecksRead,
	Statuses:     githubapi.AppPermissionsStatusesRead,
	Actions:      githubapi.AppPermissionsActionsRead,
}

// githubRollup asks for a page of the checks on a pull request's head. A check
// of a run githubAside sets apart is not the pull request's, so each check run
// names its run's event and title; one in a workflow run's suite is that run's
// job, by the same id, whose failure its log says, and any other says why in
// its own title and summary.
const githubRollup = `statusCheckRollup { contexts(first: 100) { pageInfo { hasNextPage } nodes {
          __typename
          ... on CheckRun { databaseId name status conclusion startedAt completedAt url title summary checkSuite { databaseId workflowRun { event displayTitle } } }
          ... on StatusContext { context state createdAt targetUrl }
        } } }`

// githubPullStatesQuery asks for the same page of open pull requests the REST
// listing reads, newest first.
const githubPullStatesQuery = `query($owner: String!, $name: String!, $pulls: Int!, $files: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: $pulls, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes {
        number mergeStateStatus reviewDecision changedFiles files(first: $files) { nodes { path changeType } }
        ` + githubRollup + `
      }
    }
  }
}`

type githubPullState struct {
	Number           int    `json:"number"`
	MergeStateStatus string `json:"mergeStateStatus"`
	ReviewDecision   string `json:"reviewDecision"`
	ChangedFiles     int    `json:"changedFiles"`
	Files            *struct {
		Nodes []githubPullFile `json:"nodes"`
	} `json:"files"`
	StatusCheckRollup githubRollupPage `json:"statusCheckRollup"`
}

// githubPullFile is one file a pull request changes, and how (PatchStatus).
type githubPullFile struct {
	Path       string `json:"path"`
	ChangeType string `json:"changeType"`
}

// githubRollupPage is what githubRollup answers, empty for a head with no checks.
type githubRollupPage struct {
	Contexts struct {
		PageInfo struct {
			HasNextPage bool `json:"hasNextPage"`
		} `json:"pageInfo"`
		Nodes []githubRollupContext `json:"nodes"`
	} `json:"contexts"`
}

type githubRollupContext struct {
	Typename    string `json:"__typename"`
	DatabaseID  int    `json:"databaseId"`
	Name        string `json:"name"`
	Status      string `json:"status"`
	Conclusion  string `json:"conclusion"`
	StartedAt   string `json:"startedAt"`
	CompletedAt string `json:"completedAt"`
	URL         string `json:"url"`
	Title       string `json:"title"`
	Summary     string `json:"summary"`
	CheckSuite  struct {
		DatabaseID  int `json:"databaseId"`
		WorkflowRun *struct {
			Event        string `json:"event"`
			DisplayTitle string `json:"displayTitle"`
		} `json:"workflowRun"`
	} `json:"checkSuite"`
	Context   string `json:"context"`
	State     string `json:"state"`
	CreatedAt string `json:"createdAt"`
	TargetURL string `json:"targetUrl"`
}

// pullStates fills each pull request's merge state, review decision, checks
// and, for an update's, files from one query, or refuses that part for the
// repository and leaves them unsaid; it answers each head's check runs, for pullFailures.
func (g *githubRepository) pullStates(ctx context.Context, pulls []runtime.GitHubOpenPullRequestRecord) map[int]githubHeadRuns {
	heads := map[int]githubHeadRuns{}
	if len(pulls) == 0 {
		return heads
	}
	states, ok := part(ctx, g, runtime.PartPullStates, func() (map[int]githubPullState, error) { return g.readPullStates(ctx) })
	if !ok {
		return heads
	}
	for i := range pulls {
		state, found := states[pulls[i].Number]
		if !found {
			continue
		}
		pulls[i].MergeableState, pulls[i].ReviewState = strings.ToLower(state.MergeStateStatus), strings.ToLower(state.ReviewDecision)
		if pulls[i].Head == "" {
			continue
		}
		if isUpdateBranch(pulls[i].Branch) && state.Files != nil {
			files := []runtime.PullFile{}
			for _, file := range state.Files.Nodes {
				app, _ := appDirectory(file.Path)
				files = append(files, runtime.PullFile{Path: file.Path, App: app})
			}
			pulls[i].Files, pulls[i].ChangedFiles = &files, state.ChangedFiles
		}
		pulls[i].CheckRuns, heads[i] = state.StatusCheckRollup.checks(pulls[i].Head)
		if pulls[i].Files != nil && len(state.Files.Nodes) == state.ChangedFiles {
			head := heads[i]
			head.files = state.Files.Nodes
			heads[i] = head
		}
	}
	return heads
}

// checks is each check of the page as its last run on head stands, and the
// runs themselves.
func (p githubRollupPage) checks(head string) ([]runtime.CheckRun, githubHeadRuns) {
	runs, said, workflows := rollupRuns(p.Contexts.Nodes, head)
	latest := latestChecks(runs, nil)
	return mapped(latest, func(run githubapi.CheckRun) runtime.CheckRun { return said[run.ID] }), githubHeadRuns{runs: latest, workflows: workflows}
}

// githubHeadRuns is one head's check runs and which of their suites are
// workflow runs, whose check runs are their jobs, and an update's files, none
// where GitHub listed fewer than it changes.
type githubHeadRuns struct {
	runs      []githubapi.CheckRun
	workflows map[int]bool
	files     []githubPullFile
}

// landed is which updates of an app change nothing against main, the default
// branch's head: every file they change is there as they leave it. GitHub
// compares a pull request with the commit it branched from, so it counts a
// change the default branch holds already. One query a repository, by each
// file's blob on both sides, which costs one point of GraphQL's hour however
// many files it names; a query refused leaves every update as it stands.
func (g *githubRepository) landed(ctx context.Context, main string, pulls []runtime.GitHubOpenPullRequestRecord, heads map[int]githubHeadRuns) map[int]bool {
	var declares, asks strings.Builder
	variables, found := map[string]any{}, map[int]bool{}
	for _, i := range slices.Sorted(maps.Keys(heads)) {
		if !slices.ContainsFunc(heads[i].files, func(file githubPullFile) bool { _, ok := appDirectory(file.Path); return ok }) {
			continue
		}
		found[i] = true
		for j, file := range heads[i].files {
			for side, commit := range map[string]string{"main": main, "head": pulls[i].Head} {
				name := fmt.Sprintf("%s_%d_%d", side, i, j)
				fmt.Fprintf(&declares, ", $%s: String!", name)
				fmt.Fprintf(&asks, " %s: object(expression: $%s) { oid }", name, name)
				variables[name] = commit + ":" + file.Path
			}
		}
	}
	if len(found) == 0 {
		return found
	}
	query := `query($owner: String!, $name: String!` + declares.String() + `) { repository(owner: $owner, name: $name) {` + asks.String() + ` } }`
	blobs, ok := part(ctx, g, runtime.PartPullStates, func() (map[string]struct {
		Oid string `json:"oid"`
	}, error) {
		return queried[map[string]struct {
			Oid string `json:"oid"`
		}](ctx, g, githubPullStatesRead, query, variables, "changed files")
	})
	for i := range found {
		for j, file := range heads[i].files {
			onMain, onHead := blobs[fmt.Sprintf("main_%d_%d", i, j)].Oid, blobs[fmt.Sprintf("head_%d_%d", i, j)].Oid
			found[i] = found[i] && ok && file.sameAs(onMain, onHead)
		}
	}
	return found
}

// sameAs is whether the default branch holds the file as the pull request
// leaves it, by its blob on each side, "" for none there: a file it deletes is
// on neither, and one it writes was read on both. A rename also takes away a
// file GitHub does not name, so one is never the same.
func (f githubPullFile) sameAs(main, head string) bool {
	switch f.ChangeType {
	case "ADDED", "MODIFIED":
		return head != "" && main == head
	case "DELETED":
		return main == "" && head == ""
	}
	return false
}

// pullFailures says why each pull request's failing checks failed, read last
// in a repository's read: what a later round can ask (githubWaitsPast) waits
// behind everything else the read holds.
func (g *githubRepository) pullFailures(ctx context.Context, pulls []runtime.GitHubOpenPullRequestRecord, heads map[int]githubHeadRuns) error {
	for _, i := range slices.Sorted(maps.Keys(heads)) {
		head := heads[i]
		failures := map[string]runtime.JobFailure{}
		if err := g.failures(ctx, head.runs, head.workflows, failures); err != nil {
			return err
		}
		pulls[i].Failures = stated(failures)
	}
	return nil
}

func (g *githubRepository) readPullStates(ctx context.Context) (map[int]githubPullState, error) {
	answer, err := queried[struct {
		PullRequests struct {
			Nodes []githubPullState `json:"nodes"`
		} `json:"pullRequests"`
	}](ctx, g, githubPullStatesRead, githubPullStatesQuery, map[string]any{"pulls": githubPullsPage, "files": githubPullFilesPage}, "pull request states")
	if err != nil {
		return nil, err
	}
	found := map[int]githubPullState{}
	for _, node := range answer.PullRequests.Nodes {
		found[node.Number] = node
	}
	return found, nil
}

// rollupRuns is each check on a pull request's head as the REST API names a
// check run, leaving out a run githubAside sets apart: a check run by its id,
// a commit status, which has none, by a negative one of its own, each with
// how GitHub says it stands by the same id, and the check suites that are
// workflow runs, whose check runs are their jobs. A commit status is pending
// until it succeeded or failed, an error a failure, and has one moment, when
// it was set.
func rollupRuns(contexts []githubRollupContext, head string) ([]githubapi.CheckRun, map[int]runtime.CheckRun, map[int]bool) {
	runs, said, workflows := []githubapi.CheckRun{}, map[int]runtime.CheckRun{}, map[int]bool{}
	for i, context := range contexts {
		run := githubapi.CheckRun{ID: -1 - i}
		check := runtime.CheckRun{}
		switch context.Typename {
		case "CheckRun":
			workflow := context.CheckSuite.WorkflowRun
			if workflow != nil && githubAside(githubapi.WorkflowRun{Event: workflow.Event, DisplayTitle: workflow.DisplayTitle, HeadSha: head}) {
				continue
			}
			check = runtime.CheckRun{
				Name: context.Name, Status: strings.ToLower(context.Status), Conclusion: strings.ToLower(context.Conclusion),
				StartedAt: context.StartedAt, CompletedAt: context.CompletedAt, URL: context.URL,
			}
			run.ID, run.CheckSuite.ID, run.StartedAt = cmp.Or(context.DatabaseID, run.ID), context.CheckSuite.DatabaseID, context.StartedAt
			run.Output.Title, run.Output.Summary = context.Title, context.Summary
			if workflow != nil && workflow.Event != "dynamic" && run.CheckSuite.ID != 0 {
				workflows[run.CheckSuite.ID] = true
			}
		case "StatusContext":
			check = runtime.CheckRun{Name: context.Context, Status: "pending", StartedAt: context.CreatedAt, URL: context.TargetURL}
			switch context.State {
			case "SUCCESS":
				check.Status, check.Conclusion = "completed", "success"
			case "FAILURE", "ERROR":
				check.Status, check.Conclusion = "completed", "failure"
			}
			run.StartedAt = context.CreatedAt
		default:
			continue
		}
		run.Name, run.Status, run.Conclusion = check.Name, githubapi.CheckRunStatus(check.Status), githubapi.CheckRunConclusion(check.Conclusion)
		runs, said[run.ID] = append(runs, run), check
	}
	return runs, said, workflows
}
