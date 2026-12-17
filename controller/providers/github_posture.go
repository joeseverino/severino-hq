package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a repository's security posture reads: its open alerts, the rules its
// default branch keeps, its environments and runners, and who can reach it.

// GitHubDependabotAlert is one open Dependabot alert: the package it is
// about, where the repository declares it, and the version that fixes it,
// nil where none does yet.
type GitHubDependabotAlert struct {
	Number              int     `json:"number"`
	Package             string  `json:"package"`
	Ecosystem           string  `json:"ecosystem"`
	ManifestPath        string  `json:"manifest_path"`
	Severity            string  `json:"severity"`
	FirstPatchedVersion *string `json:"first_patched_version"`
	URL                 string  `json:"url"`
}

type GitHubRules struct {
	PullRequest     bool     `json:"pull_request"`
	Reviews         int      `json:"reviews"`
	RequiredChecks  []string `json:"required_checks"`
	BlocksForcePush bool     `json:"blocks_force_push"`
	BlocksDeletion  bool     `json:"blocks_deletion"`
}

type GitHubEnvironment struct {
	Name        string   `json:"name"`
	Reviewers   []string `json:"reviewers"`
	WaitMinutes int      `json:"wait_minutes"`
	Branches    string   `json:"branches"`
}

type GitHubRunner struct {
	Name   string   `json:"name"`
	Status string   `json:"status"`
	Busy   bool     `json:"busy"`
	Labels []string `json:"labels"`
}

type GitHubAccess struct {
	Visibility           string               `json:"visibility"`
	Collaborators        []GitHubCollaborator `json:"collaborators"`
	DeployKeys           []GitHubDeployKey    `json:"deploy_keys"`
	AllowedActions       string               `json:"allowed_actions"`
	PinningRequired      bool                 `json:"pinning_required"`
	Token                string               `json:"token"`
	TokenApprovesReviews bool                 `json:"token_approves_reviews"`
	// VulnerabilityAlerts is whether GitHub raises the dependency alerts
	// Renovate opens its security fixes from.
	VulnerabilityAlerts bool `json:"vulnerability_alerts"`
	// Security is nil where the plan offers none of the features, which is
	// not "off".
	Security *GitHubSecurity `json:"security"`
}

// GitHubSecurity is the status of each feature of GitHub's
// security_and_analysis the bridge contract declares, decoded straight from
// GitHub's answer: a feature GitHub adds is not forwarded until the contract
// declares it, and one the plan does not offer is absent.
type GitHubSecurity struct {
	AdvancedSecurity                      *GitHubFeature `json:"advanced_security,omitempty"`
	CodeSecurity                          *GitHubFeature `json:"code_security,omitempty"`
	DependabotSecurityUpdates             *GitHubFeature `json:"dependabot_security_updates,omitempty"`
	SecretScanning                        *GitHubFeature `json:"secret_scanning,omitempty"`
	SecretScanningPushProtection          *GitHubFeature `json:"secret_scanning_push_protection,omitempty"`
	SecretScanningNonProviderPatterns     *GitHubFeature `json:"secret_scanning_non_provider_patterns,omitempty"`
	SecretScanningValidityChecks          *GitHubFeature `json:"secret_scanning_validity_checks,omitempty"`
	SecretScanningAIDetection             *GitHubFeature `json:"secret_scanning_ai_detection,omitempty"`
	SecretScanningDelegatedAlertDismissal *GitHubFeature `json:"secret_scanning_delegated_alert_dismissal,omitempty"`
	SecretScanningDelegatedBypass         *GitHubFeature `json:"secret_scanning_delegated_bypass,omitempty"`
}

// GitHubFeature is one feature as GitHub answers it, {"status": "enabled"},
// forwarded as its status alone.
type GitHubFeature struct {
	Status string `json:"status"`
}

// MarshalJSON is the status, or null for any word but the two the contract
// takes, so a record never fails HQ's schema over a status GitHub adds.
func (f GitHubFeature) MarshalJSON() ([]byte, error) {
	if f.Status != "enabled" && f.Status != "disabled" {
		return []byte("null"), nil
	}
	return json.Marshal(f.Status)
}

type GitHubCollaborator struct {
	Login string `json:"login"`
	Role  string `json:"role"`
}

type GitHubDeployKey struct {
	Title     string `json:"title"`
	ReadOnly  bool   `json:"read_only"`
	LastUsed  string `json:"last_used"`
	CreatedAt string `json:"created_at"`
}

// alerts is open alerts by severity, and each open Dependabot alert. A kind
// the repository cannot answer is that part refused, never zero, and its
// alerts nil.
func (g *githubRepository) alerts(ctx context.Context) (map[runtime.ReadingPartName]map[string]int, *[]GitHubDependabotAlert) {
	var dependabot *[]GitHubDependabotAlert
	found := map[runtime.ReadingPartName]map[string]int{}
	count := func(name runtime.ReadingPartName, severities []string) { found[name] = severityCounts(severities) }
	if alerts, ok := part(ctx, g, runtime.PartCodeScanning, func() ([]githubapi.CodeScanningAlertItems, error) { return g.codeScanning(ctx, nil) }); ok {
		count(runtime.PartCodeScanning, codeScanningSeverities(alerts))
	}
	if alerts, ok := part(ctx, g, runtime.PartDependabot, func() ([]githubapi.DependabotAlert, error) {
		return json200(g.api.DependabotListAlertsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.DependabotListAlertsForRepoParams{State: new("open"), PerPage: new(githubListPage)}))
	}); ok {
		severities, read := []string{}, []GitHubDependabotAlert{}
		for _, alert := range alerts {
			severities = append(severities, string(alert.SecurityAdvisory.Severity))
			read = append(read, dependabotAlert(alert))
		}
		dependabot = &read
		count(runtime.PartDependabot, severities)
	}
	if alerts, ok := part(ctx, g, runtime.PartLeakedCredentials, func() ([]githubapi.SecretScanningAlert, error) {
		return json200(g.api.SecretScanningListAlertsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.SecretScanningListAlertsForRepoParams{State: new(githubapi.SecretScanningListAlertsForRepoParamsStateOpen), PerPage: new(githubListPage)}))
	}); ok {
		severities := make([]string, len(alerts))
		for i := range alerts {
			severities[i] = "leaked"
		}
		count(runtime.PartLeakedCredentials, severities)
	}
	return found, dependabot
}

// codeScanning is the open code scanning alerts on ref, the default branch's
// for nil.
func (g *githubRepository) codeScanning(ctx context.Context, ref *string) ([]githubapi.CodeScanningAlertItems, error) {
	return json200(g.api.CodeScanningListAlertsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.CodeScanningListAlertsForRepoParams{Ref: ref, State: new(githubapi.CodeScanningListAlertsForRepoParamsStateOpen), PerPage: new(githubListPage)}))
}

func codeScanningSeverities(alerts []githubapi.CodeScanningAlertItems) []string {
	severities := []string{}
	for _, alert := range alerts {
		severities = append(severities, cmp.Or(string(alert.Rule.SecuritySeverityLevel), string(alert.Rule.Severity)))
	}
	return severities
}

// severityCounts is alerts counted by severity, lower-cased.
func severityCounts(severities []string) map[string]int {
	counts := map[string]int{}
	for _, severity := range severities {
		counts[strings.ToLower(cmp.Or(severity, "unknown"))]++
	}
	return counts
}

// pullAlerts counts each open pull request's open code scanning alerts on
// its merge ref by severity, where the repository's own were read: a pull
// request GitHub holds no merge ref of (one that conflicts, answered 404) is
// left unread, any other failure refuses the part on that pull request, and a
// spent allowance ends the reads. One whose head and checks are as HQ holds
// them, every check ended, keeps the alerts HQ holds: an analysis is a check.
func (g *githubRepository) pullAlerts(ctx context.Context, pulls []GitHubOpenPullRequestRecord, read map[runtime.ReadingPartName]map[string]int) error {
	if _, ok := read[runtime.PartCodeScanning]; !ok {
		return nil
	}
	for i := range pulls {
		if held, ok := g.alerted[pulls[i].Number]; ok && held.Head == pulls[i].Head && pulls[i].Checks != nil && pulls[i].Checks.Running == 0 {
			if checks, err := recast[[]GitHubCheckRun](held.CheckRuns); err == nil && slices.Equal(checks, pulls[i].CheckRuns) {
				pulls[i].Alerts = map[runtime.ReadingPartName]map[string]int{runtime.PartCodeScanning: held.CodeScanning}
				continue
			}
		}
		alerts, err := g.codeScanning(ctx, new(fmt.Sprintf("refs/pull/%d/merge", pulls[i].Number)))
		answered, _ := errors.AsType[*ProviderError](err)
		if answered != nil && answered.Limited {
			return err
		}
		if err != nil {
			if answered == nil || answered.HTTPStatus != http.StatusNotFound {
				refuse(ctx, runtime.PartCodeScanning, g.c.ref, fmt.Sprintf("%s#%d", g.name, pulls[i].Number), err)
			}
			continue
		}
		pulls[i].Alerts = map[runtime.ReadingPartName]map[string]int{runtime.PartCodeScanning: severityCounts(codeScanningSeverities(alerts))}
	}
	return nil
}

func dependabotAlert(alert githubapi.DependabotAlert) GitHubDependabotAlert {
	pkg := alert.Dependency.Package
	if pkg.Name == "" {
		pkg = alert.SecurityVulnerability.Package
	}
	found := GitHubDependabotAlert{
		Number: alert.Number, Package: pkg.Name, Ecosystem: pkg.Ecosystem, ManifestPath: alert.Dependency.ManifestPath,
		Severity: strings.ToLower(cmp.Or(string(alert.SecurityAdvisory.Severity), "unknown")), URL: alert.HTMLURL,
	}
	if patched := alert.SecurityVulnerability.FirstPatchedVersion.Identifier; patched != "" {
		found.FirstPatchedVersion = &patched
	}
	return found
}

// branchRules is what the default branch requires, from every ruleset that
// applies to it. Each rule is read as the variant its type names.
func branchRules(rules []githubapi.RepositoryRuleDetailed) (GitHubRules, error) {
	found := GitHubRules{RequiredChecks: []string{}}
	checks := map[string]bool{}
	for _, rule := range rules {
		raw, err := rule.MarshalJSON()
		if err != nil {
			return found, err
		}
		var kind struct {
			Type string `json:"type"`
		}
		if err := json.Unmarshal(raw, &kind); err != nil {
			return found, &ProviderError{Message: "decode GitHub branch rule", Err: err}
		}
		switch kind.Type {
		case "pull_request":
			var pull githubapi.RepositoryRulePullRequest
			if err := json.Unmarshal(raw, &pull); err != nil {
				return found, &ProviderError{Message: "decode GitHub pull request rule", Err: err}
			}
			found.PullRequest = true
			found.Reviews = max(found.Reviews, pull.Parameters.RequiredApprovingReviewCount)
		case "required_status_checks":
			var required githubapi.RepositoryRuleRequiredStatusChecks
			if err := json.Unmarshal(raw, &required); err != nil {
				return found, &ProviderError{Message: "decode GitHub status check rule", Err: err}
			}
			for _, check := range required.Parameters.RequiredStatusChecks {
				checks[check.Context] = true
			}
		case "non_fast_forward":
			found.BlocksForcePush = true
		case "deletion":
			found.BlocksDeletion = true
		}
	}
	found.RequiredChecks = sortedKeys(checks)
	return found, nil
}

func githubEnvironments(environments []githubapi.Environment) ([]GitHubEnvironment, error) {
	found := []GitHubEnvironment{}
	for _, environment := range environments {
		reviewers := map[string]bool{}
		wait := 0
		for _, rule := range environment.ProtectionRules {
			typed, err := rule.AsEnvironmentProtectionRules2()
			if err != nil {
				return nil, &ProviderError{Message: "decode GitHub environment rule", Err: err}
			}
			switch typed.Type {
			case "required_reviewers":
				required, err := rule.AsEnvironmentProtectionRules1()
				if err != nil {
					return nil, &ProviderError{Message: "decode GitHub reviewer rule", Err: err}
				}
				for _, entry := range required.Reviewers {
					user, _ := entry.Reviewer.AsSimpleUser()
					team, _ := entry.Reviewer.AsTeam()
					if name := cmp.Or(user.Login, team.Name); name != "" {
						reviewers[name] = true
					}
				}
			case "wait_timer":
				timer, err := rule.AsEnvironmentProtectionRules0()
				if err != nil {
					return nil, &ProviderError{Message: "decode GitHub wait timer rule", Err: err}
				}
				wait = timer.WaitTimer
			}
		}
		branches := "any"
		switch policy := environment.DeploymentBranchPolicy; {
		case policy.ProtectedBranches:
			branches = "protected"
		case policy.CustomBranchPolicies:
			branches = "custom"
		}
		found = append(found, GitHubEnvironment{Name: environment.Name, Reviewers: sortedKeys(reviewers), WaitMinutes: wait, Branches: branches})
	}
	return found, nil
}

func githubRunners(runners []githubapi.Runner) []GitHubRunner {
	found := []GitHubRunner{}
	for _, runner := range runners {
		labels := []string{}
		for _, label := range runner.Labels {
			labels = append(labels, label.Name)
		}
		slices.Sort(labels)
		found = append(found, GitHubRunner{Name: runner.Name, Status: runner.Status, Busy: runner.Busy, Labels: labels})
	}
	return found
}

// access is who can reach the repository and how its Actions may run.
func (g *githubRepository) access(ctx context.Context, repo githubapi.FullRepository, raw json.RawMessage) (GitHubAccess, error) {
	actions, err := json200(g.api.ActionsGetGithubActionsPermissionsRepositoryWithResponse(ctx, g.owner, g.repo))
	if err != nil {
		return GitHubAccess{}, err
	}
	workflow, err := json200(g.api.ActionsGetGithubActionsDefaultWorkflowPermissionsRepositoryWithResponse(ctx, g.owner, g.repo))
	if err != nil {
		return GitHubAccess{}, err
	}
	alerts, err := g.vulnerabilityAlerts(ctx)
	if err != nil {
		return GitHubAccess{}, err
	}
	collaborators, err := json200(g.api.ReposListCollaboratorsWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListCollaboratorsParams{PerPage: new(githubListPage)}))
	if err != nil {
		return GitHubAccess{}, err
	}
	keys, err := json200(g.api.ReposListDeployKeysWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListDeployKeysParams{PerPage: new(githubListPage)}))
	if err != nil {
		return GitHubAccess{}, err
	}
	security, err := decodeAnswer[struct {
		SecurityAndAnalysis *GitHubSecurity `json:"security_and_analysis"`
	}](raw, "GitHub repository security")
	if err != nil {
		return GitHubAccess{}, err
	}
	visibility := repo.Visibility
	if visibility == "" {
		visibility = map[bool]string{true: "private", false: "public"}[repo.Private]
	}
	access := GitHubAccess{
		Visibility: visibility, Collaborators: []GitHubCollaborator{}, DeployKeys: []GitHubDeployKey{},
		AllowedActions: string(actions.AllowedActions), PinningRequired: actions.ShaPinningRequired,
		Token: string(workflow.DefaultWorkflowPermissions), TokenApprovesReviews: workflow.CanApprovePullRequestReviews,
		VulnerabilityAlerts: alerts,
	}
	for _, collaborator := range collaborators {
		access.Collaborators = append(access.Collaborators, GitHubCollaborator{Login: collaborator.Login, Role: collaborator.RoleName})
	}
	for _, key := range keys {
		access.DeployKeys = append(access.DeployKeys, GitHubDeployKey{Title: key.Title, ReadOnly: key.ReadOnly, LastUsed: key.LastUsed, CreatedAt: key.CreatedAt})
	}
	if offered := security.SecurityAndAnalysis; offered != nil && *offered != (GitHubSecurity{}) {
		access.Security = offered
	}
	return access, nil
}

// vulnerabilityAlerts is GitHub's answer for the setting: 204 on, 404 off.
func (g *githubRepository) vulnerabilityAlerts(ctx context.Context) (bool, error) {
	_, err := g.api.ReposCheckVulnerabilityAlertsWithResponse(ctx, g.owner, g.repo)
	if httpStatus(err) == 404 {
		return false, nil
	}
	return err == nil, err
}
