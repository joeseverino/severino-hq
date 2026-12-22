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
// it can merge, where its review stands and every check on its head, commit
// statuses among them, asked in one GraphQL query per repository. GraphQL
// spends its own points budget, not the installation's REST requests: a
// connection of 100 under each of 30 pull requests costs one point
// (https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api),
// where the REST API spends a request for each head's check runs.

// githubPullStatesRead is what the query reads; a commit status needs a
// permission of its own, so the query runs under a token of its own and is
// refused alone where the installation lacks it.
var githubPullStatesRead = githubapi.AppPermissions{
	Metadata:     githubapi.AppPermissionsMetadataRead,
	PullRequests: githubapi.AppPermissionsPullRequestsRead,
	Checks:       githubapi.AppPermissionsChecksRead,
	Statuses:     githubapi.AppPermissionsStatusesRead,
	Actions:      githubapi.AppPermissionsActionsRead,
}

// githubPullStatesQuery asks for the same page of open pull requests the REST
// listing reads, newest first. A check of a run githubAside sets apart is
// not the pull request's, so each check run names its run's event and title;
// one in a workflow run's suite is that run's job, by the same id, whose
// failure its log says, and any other says why in its own title and summary.
const githubPullStatesQuery = `query($owner: String!, $name: String!, $pulls: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: $pulls, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes {
        number mergeStateStatus reviewDecision
        statusCheckRollup { contexts(first: 100) { nodes {
          __typename
          ... on CheckRun { databaseId name status conclusion startedAt completedAt url title summary checkSuite { databaseId workflowRun { event displayTitle } } }
          ... on StatusContext { context state createdAt targetUrl }
        } } }
      }
    }
  }
}`

type githubPullState struct {
	Number            int    `json:"number"`
	MergeStateStatus  string `json:"mergeStateStatus"`
	ReviewDecision    string `json:"reviewDecision"`
	StatusCheckRollup *struct {
		Contexts struct {
			Nodes []githubRollupContext `json:"nodes"`
		} `json:"contexts"`
	} `json:"statusCheckRollup"`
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

// pullStates fills each pull request's merge state, review decision and
// checks from one query, or refuses that part for the repository and leaves
// its checks unsaid; it answers each head's check runs, for pullFailures.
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
		if state.StatusCheckRollup == nil || pulls[i].Head == "" {
			continue
		}
		runs, said, workflows := rollupRuns(state.StatusCheckRollup.Contexts.Nodes, pulls[i].Head)
		pulls[i].CheckRuns = make([]runtime.CheckRun, 0, len(runs))
		for _, run := range latestChecks(runs, nil) {
			pulls[i].CheckRuns = append(pulls[i].CheckRuns, said[run.ID])
		}
		checks := summarizeChecks(runs, nil)
		pulls[i].Checks, heads[i] = &checks, githubHeadRuns{runs, workflows}
	}
	return heads
}

// githubHeadRuns is one head's check runs and which of their suites are
// workflow runs, whose check runs are their jobs.
type githubHeadRuns struct {
	runs      []githubapi.CheckRun
	workflows map[int]bool
}

// pullFailures says why each pull request's failing checks failed, read last
// in a repository's read: what a later round can ask (githubWaitsPast) waits
// behind everything else the read holds.
func (g *githubRepository) pullFailures(ctx context.Context, pulls []runtime.GitHubOpenPullRequestRecord, heads map[int]githubHeadRuns) error {
	for _, i := range slices.Sorted(maps.Keys(heads)) {
		head := heads[i]
		failures := map[string]runtime.JobFailure{}
		if err := g.failures(ctx, head.runs, nil, head.workflows, failures); err != nil {
			return err
		}
		pulls[i].Checks.Failures = stated(failures)
	}
	return nil
}

func (g *githubRepository) readPullStates(ctx context.Context) (map[int]githubPullState, error) {
	token, err := g.r.githubToken(ctx, g.c, []string{g.name}, githubPullStatesRead)
	if err != nil {
		return nil, err
	}
	raw, err := g.r.githubQuery(ctx, token, githubPullStatesQuery, map[string]any{"owner": g.owner, "name": g.repo, "pulls": githubPullsPage})
	if err != nil {
		return nil, err
	}
	answer, err := decodeAnswer[struct {
		Data struct {
			Repository *struct {
				PullRequests struct {
					Nodes []githubPullState `json:"nodes"`
				} `json:"pullRequests"`
			} `json:"repository"`
		} `json:"data"`
		Errors []struct {
			Message string `json:"message"`
		} `json:"errors"`
	}](raw, "GitHub pull request states")
	if err == nil && (len(answer.Errors) > 0 || answer.Data.Repository == nil) {
		err = (&ProviderError{Message: "GitHub refused the pull request states query"}).Told(fmt.Sprintf("%+v", answer.Errors))
	}
	if err != nil {
		return nil, err
	}
	found := map[int]githubPullState{}
	for _, node := range answer.Data.Repository.PullRequests.Nodes {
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
