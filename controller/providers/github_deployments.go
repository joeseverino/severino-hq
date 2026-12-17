package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What the GitHub App reads of a repository's deployments: the newest to each
// environment, and production's releases, each with how it ended.

type GitHubDeployment struct {
	Environment string `json:"environment"`
	SHA         string `json:"sha"`
	CreatedAt   string `json:"created_at"`
	State       string `json:"state"`
	// StateAt is when its newest status was posted, as a release's deploy
	// began once approved, long after Resolve recorded it.
	StateAt string `json:"state_at,omitempty"`
	// Description is its newest status's, which with State says where a
	// release stands before its deploy ends (deploy/outcomes.json's standings).
	Description string `json:"description,omitempty"`
	URL         string `json:"url"`
	// RunID is the workflow run its newest status's log names, 0 for none.
	RunID int `json:"run_id,omitempty"`
	// CheckFailed is whether its status is an outcome deploy/outcomes.json
	// declares with a check failed, as a release live with one failed is.
	CheckFailed bool `json:"check_failed"`
	// Image is the digest-pinned image its payload names, as Deploy records
	// it: what production was asked to run, which HQ compares with the
	// digest it runs.
	Image string `json:"image,omitempty"`
	// Outcome is the outcome deploy/outcomes.json names that its deploy
	// reported ("live", "not-deployed"), and EndedAt when it reported it;
	// both "" while it reported none.
	Outcome string `json:"outcome,omitempty"`
	EndedAt string `json:"ended_at,omitempty"`
	// ApprovedBy is the login that approved a release's run, as GitHub's
	// reviews of the run record it; "" where no one did.
	ApprovedBy string `json:"approved_by,omitempty"`
	// Subject is a release's commit's subject line, and PullRequest the
	// merged pull request that brought the commit, nil where none did.
	Subject     string             `json:"subject,omitempty"`
	PullRequest *GitHubReleasePull `json:"pull_request,omitempty"`
	// Run is the HQ run its payload names, as an app update's apply makes
	// one (githubDeploy); "" for a deployment another tool made.
	Run string `json:"run,omitempty"`
}

// GitHubReleasePull is the merged pull request a release's commit came from.
type GitHubReleasePull struct {
	Number int    `json:"number"`
	Title  string `json:"title"`
	URL    string `json:"url"`
}

// deployments is the newest deployment to each environment, and production's
// last githubReleasesKept, newest first: GitHub lists them so. Each carries
// its latest status, and the outcome its deploy reported.
func (g *githubRepository) deployments(ctx context.Context) ([]GitHubDeployment, error) {
	listed, err := json200(g.api.ReposListDeploymentsWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListDeploymentsParams{PerPage: new(githubDeploymentsPage)}))
	if err != nil {
		return nil, err
	}
	kept := map[string]int{}
	found := []GitHubDeployment{}
	for _, deployment := range listed {
		releases := deployment.Environment == githubProduction
		if kept[deployment.Environment] > 0 && (!releases || kept[deployment.Environment] >= githubReleasesKept) {
			continue
		}
		kept[deployment.Environment]++
		record, err := g.deployment(ctx, deployment, releases)
		if err != nil {
			return nil, err
		}
		found = append(found, record)
	}
	return found, nil
}

// deployment is one deployment with its latest status, the outcome deploy/
// outcomes.json declares that its newest status naming one reports and, for a
// release, who approved its run, its commit's subject
// and the pull request that merged it, taken from HQ's record where it holds
// them for the same commit, and the approver for the same run. A release keeps its
// outcome once a newer one goes live and GitHub marks it inactive.
func (g *githubRepository) deployment(ctx context.Context, deployment githubapi.Deployment, release bool) (GitHubDeployment, error) {
	payload := payloadOf(deployment.Payload)
	record := GitHubDeployment{Environment: deployment.Environment, SHA: deployment.Sha, CreatedAt: deployment.CreatedAt, Image: payload.Image, Run: payload.Run}
	statuses, err := json200(g.api.ReposListDeploymentStatusesWithResponse(ctx, g.owner, g.repo, strconv.Itoa(deployment.ID), &githubapi.ReposListDeploymentStatusesParams{PerPage: new(githubStatusesPage)}))
	if err != nil {
		return record, err
	}
	if len(statuses) > 0 {
		record.State, record.StateAt, record.Description = string(statuses[0].State), statuses[0].CreatedAt, statuses[0].Description
		record.URL = cmp.Or(statuses[0].LogURL, statuses[0].TargetURL)
		record.RunID = runOf(record.URL)
	}
	for _, status := range statuses {
		if outcome, declared := host.ReportedOutcome(string(status.State), status.Description); declared {
			record.Outcome, record.EndedAt, record.CheckFailed = outcome.Name, status.CreatedAt, outcome.CheckFailed
			break
		}
	}
	if !release {
		return record, nil
	}
	held, holds := g.released[record.SHA]
	// HQ holds an approver, empty included, only once the release left waiting,
	// where no approval can change it; a release still waiting is asked again.
	if holds && held.URL == record.URL && held.ApprovedBy != nil {
		record.ApprovedBy = *held.ApprovedBy
	} else if record.ApprovedBy, err = g.approver(ctx, record.URL); err != nil {
		return record, err
	}
	if holds {
		record.Subject = held.Subject
		record.PullRequest, err = recast[*GitHubReleasePull](held.PullRequest)
		return record, err
	}
	commit, err := json200(g.api.ReposGetCommitWithResponse(ctx, g.owner, g.repo, record.SHA))
	if err != nil {
		return record, err
	}
	record.Subject = githubHead(commit).Message
	record.PullRequest, err = g.mergedPull(ctx, record.SHA)
	return record, err
}

// mergedPull is the merged pull request GitHub associates with commit, the
// first it lists; nil for a commit pushed without one.
func (g *githubRepository) mergedPull(ctx context.Context, commit string) (*GitHubReleasePull, error) {
	pulls, err := json200(g.api.ReposListPullRequestsAssociatedWithCommitWithResponse(ctx, g.owner, g.repo, commit))
	if err != nil {
		return nil, err
	}
	for _, pull := range pulls {
		if pull.MergedAt != "" {
			return &GitHubReleasePull{Number: pull.Number, Title: pull.Title, URL: pull.HTMLURL}, nil
		}
	}
	return nil, nil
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

// GitHubDeploymentSpec is a github.deployment declaration.
type GitHubDeploymentSpec = runtime.GitHubDeploymentSpec

// githubDeploy makes the run's deployment where none is yet, then posts its
// declared state unless its newest status says it already.
func (r *Registry) githubDeploy(ctx context.Context, spec GitHubDeploymentSpec, _ Object, apply bool) (Result, error) {
	which := short(spec.Sha, 7) + " of " + spec.Repository + " to " + spec.Environment
	if !apply {
		return Result{Changed: true, Message: "Would mark the deployment of " + which + " " + string(spec.State) + "."}, nil
	}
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
			return Result{Message: "The deployment of " + which + " is " + string(spec.State) + "."}, nil
		}
	}
	body := githubapi.ReposCreateDeploymentStatusJSONRequestBody{State: githubapi.ReposCreateDeploymentStatusJSONBodyState(spec.State), LogURL: spec.LogURL}
	if _, err := json201(write.ReposCreateDeploymentStatusWithResponse(ctx, g.owner, g.repo, strconv.Itoa(id), body)); err != nil {
		return Result{}, err
	}
	return Result{Changed: true, Message: "Marked the deployment of " + which + " " + string(spec.State) + "."}, nil
}

// deploymentOfRun is the ID of the deployment of spec's commit to its
// environment whose payload names its run, 0 where none does.
func (g *githubRepository) deploymentOfRun(ctx context.Context, spec GitHubDeploymentSpec) (int, error) {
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
