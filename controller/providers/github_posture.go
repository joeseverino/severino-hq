package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a repository's security posture reads: its open alerts, the rules its
// default branch keeps, its environments and runners, and who can reach it.

// alerts is open alerts by severity, and each open Dependabot alert. A kind
// the repository cannot answer is that part refused, never zero, and its
// alerts nil.
func (g *githubRepository) alerts(ctx context.Context) (map[string]map[string]int, *[]runtime.DependabotAlert) {
	var code []githubapi.CodeScanningAlertItems
	var updates []githubapi.DependabotAlert
	var leaked []githubapi.SecretScanningAlert
	var codeRead, updatesRead, leakedRead bool
	_ = together( // Each is a part of its own, refused by itself.
		func() error {
			code, codeRead = part(ctx, g, runtime.PartCodeScanning, func() ([]githubapi.CodeScanningAlertItems, error) { return g.codeScanning(ctx, nil) })
			return nil
		},
		func() error {
			updates, updatesRead = part(ctx, g, runtime.PartDependabot, func() ([]githubapi.DependabotAlert, error) {
				return json200(g.api.DependabotListAlertsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.DependabotListAlertsForRepoParams{State: new("open"), PerPage: new(githubListPage)}))
			})
			return nil
		},
		func() error {
			leaked, leakedRead = part(ctx, g, runtime.PartLeakedCredentials, func() ([]githubapi.SecretScanningAlert, error) {
				return json200(g.api.SecretScanningListAlertsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.SecretScanningListAlertsForRepoParams{State: new(githubapi.SecretScanningListAlertsForRepoParamsStateOpen), PerPage: new(githubListPage)}))
			})
			return nil
		},
	)
	var dependabot *[]runtime.DependabotAlert
	found := map[string]map[string]int{}
	if len(updates) > 0 {
		code = slices.DeleteFunc(code, repeatsDependabot)
	}
	if codeRead {
		found[string(runtime.PartCodeScanning)] = severityCounts(codeScanningSeverities(code))
	}
	if updatesRead {
		severities, read := []string{}, []runtime.DependabotAlert{}
		for _, alert := range updates {
			severities = append(severities, string(alert.SecurityAdvisory.Severity))
			read = append(read, dependabotAlert(alert))
		}
		dependabot = &read
		found[string(runtime.PartDependabot)] = severityCounts(severities)
	}
	if leakedRead {
		found[string(runtime.PartLeakedCredentials)] = severityCounts(slices.Repeat([]string{"leaked"}, len(leaked)))
	}
	return found, dependabot
}

// codeScanning is the open code scanning alerts on ref, the default branch's
// for nil.
func (g *githubRepository) codeScanning(ctx context.Context, ref *string) ([]githubapi.CodeScanningAlertItems, error) {
	return json200(g.api.CodeScanningListAlertsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.CodeScanningListAlertsForRepoParams{Ref: ref, State: new(githubapi.CodeScanningListAlertsForRepoParamsStateOpen), PerPage: new(githubListPage)}))
}

// repeatsDependabot is whether a code scanning alert is OpenSSF Scorecard's
// one result for every known vulnerability among the dependencies, each of
// which Dependabot raises an alert of its own for.
func repeatsDependabot(alert githubapi.CodeScanningAlertItems) bool {
	return alert.Tool.Name == "Scorecard" && alert.Rule.ID == "VulnerabilitiesID"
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
// left unread, and any other failure refuses the part on that pull request.
// One whose head and checks are as HQ holds
// them, every check ended, keeps the alerts HQ holds: an analysis is a check.
func (g *githubRepository) pullAlerts(ctx context.Context, pulls []runtime.GitHubOpenPullRequestRecord, read map[string]map[string]int) []map[string]map[string]int {
	counts := make([]map[string]map[string]int, len(pulls))
	if _, ok := read[string(runtime.PartCodeScanning)]; !ok {
		return counts
	}
	_ = eachTogether(len(pulls), func(i int) error {
		if held, ok := g.alerted[pulls[i].Number]; ok && held.Head == pulls[i].Head && checksEnded(pulls[i].CheckRuns) {
			if slices.EqualFunc(held.CheckRuns, pulls[i].CheckRuns, sameCheck) {
				counts[i] = map[string]map[string]int{string(runtime.PartCodeScanning): held.CodeScanning}
				return nil
			}
		}
		alerts, err := g.codeScanning(ctx, new(fmt.Sprintf("refs/pull/%d/merge", pulls[i].Number)))
		if err != nil {
			if httpStatus(err) != http.StatusNotFound {
				refuse(ctx, runtime.PartCodeScanning, g.c.ref, fmt.Sprintf("%s#%d", g.name, pulls[i].Number), err)
			}
			return nil
		}
		counts[i] = map[string]map[string]int{string(runtime.PartCodeScanning): severityCounts(codeScanningSeverities(alerts))}
		return nil
	})
	return counts
}

func dependabotAlert(alert githubapi.DependabotAlert) runtime.DependabotAlert {
	pkg := alert.Dependency.Package
	if pkg.Name == "" {
		pkg = alert.SecurityVulnerability.Package
	}
	found := runtime.DependabotAlert{
		Number: alert.Number, Package: pkg.Name, Ecosystem: pkg.Ecosystem, ManifestPath: alert.Dependency.ManifestPath,
		Severity: strings.ToLower(cmp.Or(string(alert.SecurityAdvisory.Severity), "unknown")), Scope: alert.Dependency.Scope, URL: alert.HTMLURL,
	}
	if patched := alert.SecurityVulnerability.FirstPatchedVersion.Identifier; patched != "" {
		found.FirstPatchedVersion = &patched
	}
	return found
}

// branchRules is what the default branch requires, from every ruleset that
// applies to it. Each rule is read as the variant its type names.
func branchRules(rules []githubapi.RepositoryRuleDetailed) (runtime.BranchRules, error) {
	found := runtime.BranchRules{RequiredChecks: []string{}}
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

func githubEnvironments(environments []githubapi.Environment) ([]runtime.DeployEnvironment, error) {
	found := []runtime.DeployEnvironment{}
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
					reviewer, err := githubNamed(entry.Reviewer)
					if err != nil {
						return nil, err
					}
					if name := cmp.Or(reviewer.Login, reviewer.Name); name != "" {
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
		found = append(found, runtime.DeployEnvironment{Name: environment.Name, Reviewers: sortedKeys(reviewers), WaitMinutes: wait, Branches: branches})
	}
	return found, nil
}

func githubRunners(runners []githubapi.Runner) []runtime.ActionsRunner {
	found := []runtime.ActionsRunner{}
	for _, runner := range runners {
		labels := []string{}
		for _, label := range runner.Labels {
			labels = append(labels, label.Name)
		}
		slices.Sort(labels)
		found = append(found, runtime.ActionsRunner{Name: runner.Name, Status: runner.Status, Busy: runner.Busy, Labels: labels})
	}
	return found
}

// access is who can reach the repository and how its Actions may run.
func (g *githubRepository) access(ctx context.Context, repo githubapi.FullRepository, raw json.RawMessage) (runtime.RepositoryAccess, error) {
	actions, err := json200(g.api.ActionsGetGithubActionsPermissionsRepositoryWithResponse(ctx, g.owner, g.repo))
	if err != nil {
		return runtime.RepositoryAccess{}, err
	}
	// The first alone, since a token refused one of them is refused them all.
	var workflow githubapi.ActionsGetDefaultWorkflowPermissions
	var alerts bool
	var collaborators []githubapi.Collaborator
	var keys []githubapi.DeployKey
	if err := together(
		into(&workflow, func() (githubapi.ActionsGetDefaultWorkflowPermissions, error) {
			return json200(g.api.ActionsGetGithubActionsDefaultWorkflowPermissionsRepositoryWithResponse(ctx, g.owner, g.repo))
		}),
		into(&alerts, func() (bool, error) { return g.vulnerabilityAlerts(ctx) }),
		into(&collaborators, func() ([]githubapi.Collaborator, error) {
			return json200(g.api.ReposListCollaboratorsWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListCollaboratorsParams{PerPage: new(githubListPage)}))
		}),
		into(&keys, func() ([]githubapi.DeployKey, error) {
			return json200(g.api.ReposListDeployKeysWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListDeployKeysParams{PerPage: new(githubListPage)}))
		}),
	); err != nil {
		return runtime.RepositoryAccess{}, err
	}
	security, err := githubSecurity(raw)
	if err != nil {
		return runtime.RepositoryAccess{}, err
	}
	visibility := repo.Visibility
	if visibility == "" {
		visibility = map[bool]string{true: "private", false: "public"}[repo.Private]
	}
	access := runtime.RepositoryAccess{
		Visibility: visibility, Collaborators: []runtime.Collaborator{}, DeployKeys: []runtime.DeployKey{},
		AllowedActions: string(actions.AllowedActions), PinningRequired: actions.ShaPinningRequired,
		Token: runtime.RepositoryAccessToken(workflow.DefaultWorkflowPermissions), TokenApprovesReviews: workflow.CanApprovePullRequestReviews,
		VulnerabilityAlerts: alerts, Security: security,
	}
	for _, collaborator := range collaborators {
		access.Collaborators = append(access.Collaborators, runtime.Collaborator{Login: collaborator.Login, Role: collaborator.RoleName})
	}
	for _, key := range keys {
		access.DeployKeys = append(access.DeployKeys, runtime.DeployKey{Title: key.Title, ReadOnly: key.ReadOnly, LastUsed: key.LastUsed, CreatedAt: key.CreatedAt})
	}
	return access, nil
}

// githubSecurity is the status of each feature of security_and_analysis the
// contract declares, one GitHub answers with a word of its own left out; nil
// where the plan offers none of them.
func githubSecurity(raw json.RawMessage) (*runtime.Security, error) {
	answer, err := decodeAnswer[struct {
		SecurityAndAnalysis map[string]struct {
			Status string `json:"status"`
		} `json:"security_and_analysis"`
	}](raw, "GitHub repository security")
	if err != nil {
		return nil, err
	}
	statuses := map[string]string{}
	for name, feature := range answer.SecurityAndAnalysis {
		if feature.Status == "enabled" || feature.Status == "disabled" {
			statuses[name] = feature.Status
		}
	}
	security, err := recast[runtime.Security](statuses)
	if err != nil || security == (runtime.Security{}) {
		return nil, err
	}
	return &security, nil
}

// vulnerabilityAlerts is GitHub's answer for the setting: 204 on, 404 off.
func (g *githubRepository) vulnerabilityAlerts(ctx context.Context) (bool, error) {
	_, err := g.api.ReposCheckVulnerabilityAlertsWithResponse(ctx, g.owner, g.repo)
	if httpStatus(err) == 404 {
		return false, nil
	}
	return err == nil, err
}
