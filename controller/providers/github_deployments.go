package providers

import (
	"context"
	"encoding/json"
	"slices"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What the GitHub App reads of a repository's deployments: the newest to each
// environment, and production's releases, each with how it ended.

// githubDeploymentsQuery is every one of them with its newest statuses, each
// release's commit and the pull requests it came by, and the newest release
// published: one query, where the REST API spends a request for each
// deployment's statuses and two for a release's commit. GitHub lists each
// newest first.
const githubDeploymentsQuery = `query($owner: String!, $name: String!, $page: Int!, $production: String!, $releases: Int!, $statuses: Int!) {
  repository(owner: $owner, name: $name) {
    newest: deployments(first: $page, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { ...deployed } }
    production: deployments(first: $releases, environments: [$production], orderBy: {field: CREATED_AT, direction: DESC}) { nodes { ...deployed } }
    releases(first: 1, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { tagName url publishedAt } }
  }
}
fragment deployed on Deployment {
  environment commitOid createdAt payload
  statuses(first: $statuses) { nodes { state description logUrl createdAt } }
  commit { message associatedPullRequests(first: 10) { nodes { number title url mergedAt } } }
}`

// githubNodes is a connection's page.
type githubNodes[T any] struct {
	Nodes []T `json:"nodes"`
}

// githubDeployment is one deployment as the query answers it. Its payload is
// the JSON its creator sent, which GraphQL sends as a JSON string of it.
type githubDeployment struct {
	Environment string `json:"environment"`
	CommitOid   string `json:"commitOid"`
	CreatedAt   string `json:"createdAt"`
	Payload     string `json:"payload"`
	Statuses    githubNodes[struct {
		State       string `json:"state"`
		Description string `json:"description"`
		LogURL      string `json:"logUrl"`
		CreatedAt   string `json:"createdAt"`
	}] `json:"statuses"`
	Commit struct {
		Message                string `json:"message"`
		AssociatedPullRequests githubNodes[struct {
			Number   int    `json:"number"`
			Title    string `json:"title"`
			URL      string `json:"url"`
			MergedAt string `json:"mergedAt"`
		}] `json:"associatedPullRequests"`
	} `json:"commit"`
}

// deployments is the newest deployment to each environment, and production's
// last githubReleasesKept, newest first, and the newest release published, nil
// for none. A full page may have left a release off for other environments'
// deployments, so production's are then the ones listed alone.
func (g *githubRepository) deployments(ctx context.Context) ([]runtime.Deployment, *runtime.PublishedRelease, error) {
	answer, err := queried[struct {
		Newest     githubNodes[githubDeployment] `json:"newest"`
		Production githubNodes[githubDeployment] `json:"production"`
		Releases   githubNodes[struct {
			TagName     string `json:"tagName"`
			URL         string `json:"url"`
			PublishedAt string `json:"publishedAt"`
		}] `json:"releases"`
	}](ctx, g, githubRead, githubDeploymentsQuery, map[string]any{
		"page": githubDeploymentsPage, "production": githubProduction, "releases": githubReleasesKept, "statuses": githubStatusesPage,
	}, "deployments")
	if err != nil {
		return nil, nil, err
	}
	listed := answer.Newest.Nodes
	if len(listed) == githubDeploymentsPage {
		others := slices.DeleteFunc(listed, func(each githubDeployment) bool { return each.Environment == githubProduction })
		listed = slices.Concat(answer.Production.Nodes, others)
	}
	kept := map[string]int{}
	found := []runtime.Deployment{}
	for _, deployment := range listed {
		releases := deployment.Environment == githubProduction
		if kept[deployment.Environment] > 0 && (!releases || kept[deployment.Environment] >= githubReleasesKept) {
			continue
		}
		kept[deployment.Environment]++
		record, err := g.deployment(ctx, deployment, releases)
		if err != nil {
			return nil, nil, err
		}
		found = append(found, record)
	}
	var published *runtime.PublishedRelease
	for _, release := range answer.Releases.Nodes {
		published = &runtime.PublishedRelease{Tag: release.TagName, URL: release.URL, PublishedAt: release.PublishedAt}
	}
	return found, published, nil
}

// deployment is one deployment with its latest status, the outcome deploy/
// outcomes.json declares that its newest status naming one reports and, for a
// release, its commit's subject, the pull request that merged it and who
// approved its run, the last taken from HQ's record where it holds one for the
// same run. A release keeps its
// outcome once a newer one goes live and GitHub marks it inactive.
func (g *githubRepository) deployment(ctx context.Context, deployment githubDeployment, release bool) (runtime.Deployment, error) {
	var sent string
	_ = json.Unmarshal([]byte(deployment.Payload), &sent)
	payload := payloadOf(json.RawMessage(sent))
	record := runtime.Deployment{Environment: deployment.Environment, Sha: deployment.CommitOid, CreatedAt: deployment.CreatedAt, Image: payload.Image, Run: payload.Run}
	statuses := deployment.Statuses.Nodes
	if len(statuses) > 0 {
		record.State, record.StateAt, record.Description = strings.ToLower(statuses[0].State), statuses[0].CreatedAt, statuses[0].Description
		record.URL = statuses[0].LogURL
	}
	for _, status := range statuses {
		if outcome, declared := host.ReportedOutcome(strings.ToLower(status.State), status.Description); declared {
			record.Outcome, record.EndedAt = outcome.Name, status.CreatedAt
			break
		}
	}
	if !release {
		return record, nil
	}
	record.Subject = githubSubject(deployment.Commit.Message)
	for _, pull := range deployment.Commit.AssociatedPullRequests.Nodes {
		if pull.MergedAt != "" {
			record.PullRequest = &runtime.ReleasePull{Number: pull.Number, Title: pull.Title, URL: pull.URL}
			break
		}
	}
	held, holds := g.released[record.Sha]
	// HQ holds an approver, empty included, only once the release left waiting,
	// where no approval can change it; a release still waiting is asked again.
	if holds && held.URL == record.URL && held.ApprovedBy != nil {
		record.ApprovedBy = *held.ApprovedBy
		return record, nil
	}
	var err error
	record.ApprovedBy, err = g.approver(ctx, record.URL)
	return record, err
}

// approver is who approved the workflow run a deployment's log names, as
// GitHub's reviews of the run record it: "" for a run no one approved, or a
// log that names no run.
func (g *githubRepository) approver(ctx context.Context, link string) (string, error) {
	run := runOf(link)
	if run == 0 {
		return "", nil
	}
	reviews, err := json200(g.api.ActionsGetReviewsForRunWithResponse(ctx, g.owner, g.repo, strconv.Itoa(run)))
	if err != nil {
		return "", err
	}
	approver := ""
	for _, review := range reviews {
		if review.State == githubapi.EnvironmentApprovalsStateApproved {
			approver = review.User.Login
		}
	}
	return approver, nil
}

// runOf is the workflow run a log address names (".../actions/runs/<id>..."),
// 0 for an address that names none.
func runOf(link string) int {
	_, run, found := strings.Cut(link, "/actions/runs/")
	run, _, _ = strings.Cut(run, "/")
	run, _, _ = strings.Cut(run, "?")
	id, err := strconv.Atoi(run)
	if !found || err != nil || id <= 0 {
		return 0
	}
	return id
}

// deploymentPayload is what a deployment's payload names: the image Deploy
// asked production to run, or the HQ run an apply's deployment is of.
type deploymentPayload struct {
	Image string `json:"image,omitempty"`
	Run   string `json:"run,omitempty"`
}

// payloadOf is what a deployment's payload names, empty for a payload of
// another shape: a creator may send any object or a string.
func payloadOf(payload json.RawMessage) deploymentPayload {
	var named deploymentPayload
	if json.Unmarshal(payload, &named) != nil {
		return deploymentPayload{}
	}
	return named
}

// An app update's apply on one machine as a GitHub deployment: HQ asks it to
// stand at a state, and GitHub's deployment_status event, which HQ reads
// back, is the record of how it stands. The deployment is found by the run
// its payload names before one is made, so asking again reuses it.

// githubDeploymentWrite is what a deployment's token holds: Deployments
// write, to make the deployment and post its statuses.
var githubDeploymentWrite = githubapi.AppPermissions{Deployments: githubapi.AppPermissionsDeploymentsWrite}

// deploymentStands is each state a deployment is marked at, in words.
var deploymentStands = map[runtime.GitHubDeploymentState]string{
	runtime.GitHubDeploymentStateInProgress: "in progress",
	runtime.GitHubDeploymentStateSuccess:    "successful",
	runtime.GitHubDeploymentStateFailure:    "failed",
}

// githubDeploy makes the run's deployment where none is yet, then posts its
// declared state unless its newest status says it already.
func (r *Registry) githubDeploy(ctx context.Context, spec runtime.GitHubDeploymentSpec, _ Object) (Result, error) {
	which := short(spec.Sha, 7) + " of " + spec.Repository + " to " + spec.Environment
	stands := deploymentStands[spec.State]
	c, err := r.githubConnection("")
	if err != nil {
		return Result{}, err
	}
	g := r.githubRepository(ctx, c, spec.Repository)
	write := r.githubAs(ctx, c, []string{spec.Repository}, githubDeploymentWrite)
	id, err := g.deploymentOfRun(ctx, spec)
	if err != nil {
		return Result{}, err
	}
	if id == 0 {
		payload, _ := json.Marshal(deploymentPayload{Run: spec.Run})
		body := githubapi.ReposCreateDeploymentJSONRequestBody{
			Ref:         spec.Sha,
			Environment: spec.Environment,
			Payload:     payload,
			Task:        "deploy",
			Description: "Applied by HQ",
			// The commit's checks passed before its merge; the default branch
			// is never merged into it.
			AutoMerge:        new(false),
			RequiredContexts: new([]string{}),
		}
		made, err := json201(write.ReposCreateDeploymentWithResponse(ctx, g.owner, g.repo, body))
		if err != nil {
			return Result{}, err
		}
		if made.ID == 0 {
			return Result{}, &ProviderError{Message: "GitHub made no deployment of " + which + "."}
		}
		id = made.ID
	} else {
		statuses, err := json200(g.api.ReposListDeploymentStatusesWithResponse(ctx, g.owner, g.repo, strconv.Itoa(id), &githubapi.ReposListDeploymentStatusesParams{PerPage: new(1)}))
		if err != nil {
			return Result{}, err
		}
		if len(statuses) > 0 && string(statuses[0].State) == string(spec.State) && statuses[0].LogURL == spec.LogURL {
			return Result{Message: "The deployment of " + which + " is " + stands + "."}, nil
		}
	}
	body := githubapi.ReposCreateDeploymentStatusJSONRequestBody{State: githubapi.ReposCreateDeploymentStatusJSONBodyState(spec.State), LogURL: spec.LogURL}
	if _, err := json201(write.ReposCreateDeploymentStatusWithResponse(ctx, g.owner, g.repo, strconv.Itoa(id), body)); err != nil {
		return Result{}, err
	}
	return Result{Changed: true, Message: "Marked the deployment of " + which + " " + stands + "."}, nil
}

// deploymentOfRun is the ID of the deployment of spec's commit to its
// environment whose payload names its run, 0 where none does.
func (g *githubRepository) deploymentOfRun(ctx context.Context, spec runtime.GitHubDeploymentSpec) (int, error) {
	listed, err := json200(g.api.ReposListDeploymentsWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListDeploymentsParams{Sha: new(spec.Sha), Environment: new(spec.Environment), PerPage: new(githubDeploymentsPage)}))
	if err != nil {
		return 0, err
	}
	for _, deployment := range listed {
		if payloadOf(deployment.Payload).Run == spec.Run {
			return deployment.ID, nil
		}
	}
	return 0, nil
}
