package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
)

// What the GitHub App reads of a repository's deployments: the newest to each
// environment, and production's releases, each with how it ended.

type GitHubDeployment struct {
	Environment string               `json:"environment"`
	SHA         string               `json:"sha"`
	CreatedAt   string               `json:"created_at"`
	State       string               `json:"state"`
	URL         string               `json:"url"`
	Verified    []GitHubVerification `json:"verified"`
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
}

// GitHubReleasePull is the merged pull request a release's commit came from.
type GitHubReleasePull struct {
	Number int    `json:"number"`
	Title  string `json:"title"`
	URL    string `json:"url"`
}

type GitHubVerification struct {
	Name       string `json:"name"`
	Conclusion string `json:"conclusion"`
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
// outcomes.json declares that its newest status naming one reports, what its
// job verified and, for a release, who approved its run, its commit's subject
// and the pull request that merged it. A release keeps its
// outcome once a newer one goes live and GitHub marks it inactive.
func (g *githubRepository) deployment(ctx context.Context, deployment githubapi.Deployment, release bool) (GitHubDeployment, error) {
	record := GitHubDeployment{Environment: deployment.Environment, SHA: deployment.Sha, CreatedAt: deployment.CreatedAt, Image: payloadImage(deployment.Payload), Verified: []GitHubVerification{}}
	statuses, err := json200(g.api.ReposListDeploymentStatusesWithResponse(ctx, g.owner, g.repo, strconv.Itoa(deployment.ID), &githubapi.ReposListDeploymentStatusesParams{PerPage: new(githubStatusesPage)}))
	if err != nil {
		return record, err
	}
	if len(statuses) > 0 {
		record.State, record.URL = string(statuses[0].State), cmp.Or(statuses[0].LogURL, statuses[0].TargetURL)
	}
	for _, status := range statuses {
		if outcome, declared := host.ReportedOutcome(string(status.State), status.Description); declared {
			record.Outcome, record.EndedAt, record.CheckFailed = outcome.Name, status.CreatedAt, outcome.CheckFailed
			break
		}
	}
	if record.Verified, err = g.verifications(ctx, record.URL); err != nil {
		return record, err
	}
	if !release {
		return record, nil
	}
	if record.ApprovedBy, err = g.approver(ctx, record.URL); err != nil {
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
	_, run, found := strings.Cut(link, "/actions/runs/")
	run, _, _ = strings.Cut(run, "/")
	run, _, _ = strings.Cut(run, "?")
	if !found || run == "" || strings.Trim(run, "0123456789") != "" {
		return "", nil
	}
	reviews, err := json200(g.api.ActionsGetReviewsForRunWithResponse(ctx, g.owner, g.repo, run))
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

// payloadImage is the image a deployment's payload names, or "" for a payload
// of another shape: a creator may send any object or a string.
func payloadImage(payload json.RawMessage) string {
	var named struct {
		Image string `json:"image"`
	}
	if json.Unmarshal(payload, &named) != nil {
		return ""
	}
	return named.Image
}

// verifications is what the job that made a deployment verified before it
// deployed: its steps named for verifying. The deployment's own log link names
// the job, so nothing here guesses which run deployed.
func (g *githubRepository) verifications(ctx context.Context, link string) ([]GitHubVerification, error) {
	_, job, found := strings.Cut(link, "/job/")
	job, _, _ = strings.Cut(job, "/")
	job, _, _ = strings.Cut(job, "?")
	found = found && job != "" && strings.Trim(job, "0123456789") == ""
	verified := []GitHubVerification{}
	if !found {
		return verified, nil
	}
	answer, err := json200(g.api.ActionsGetJobForWorkflowRunWithResponse(ctx, g.owner, g.repo, job))
	if err != nil {
		return nil, err
	}
	for _, step := range answer.Steps {
		if strings.HasPrefix(strings.ToLower(step.Name), "verify") {
			verified = append(verified, GitHubVerification{Name: step.Name, Conclusion: step.Conclusion})
		}
	}
	return verified, nil
}
