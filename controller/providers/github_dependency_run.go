package providers

import (
	"context"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// HQ's dependency update run. HQ plans it (which repositories, by owner, and
// whether a run is due); this controller hands it to root as the grant
// host.DependencyUpdates (github_grant.go). Root runs Renovate outside this
// container and gives the next pass the result, which is the
// github.dependency_run reading.

// DependencyHandoffName is the file root takes from HQ_CONTROLLER_OUT.
var DependencyHandoffName = host.DependencyUpdates.HandoffName()

const (
	// dependencyRunMaxBytes bounds the result root gives: a run per owner,
	// each naming repositories, is far smaller.
	dependencyRunMaxBytes = 1 << 20
	// dependencyHandedOff is a run's outcome before root reports one.
	dependencyHandedOff = "handed_off"
)

var (
	githubRunOwner      = api.MustPattern("GitHubDependencyRunRecord", "properties", "owner")
	githubRunRepository = api.MustPattern("GitHubDependencyRunRecord", "properties", "repositories", "items")
	githubRunOutcome    = api.MustPattern("GitHubDependencyRunRecord", "properties", "outcome")
	githubRunBranch     = api.MustPattern("GitHubDependencyRunBranch", "properties", "branch")
	githubRunResult     = api.MustPattern("GitHubDependencyRunBranch", "properties", "result")
	githubRunBranches   = api.MustLimit("GitHubDependencyRunRecord", "properties", "branches", "maxItems")
	githubRunUpgrades   = api.MustLimit("GitHubDependencyRunBranch", "properties", "upgrades", "maxItems")
	githubRunImageMoved = api.MustPattern("GitHubDependencyRunUpgrade", "properties", "image")
	githubRunTag        = api.MustPattern("GitHubDependencyRunUpgrade", "properties", "tag")
	githubRunDigest     = api.MustPattern("GitHubDependencyRunUpgrade", "properties", "digest")
	githubRunUpdateType = api.MustPattern("GitHubDependencyRunUpgrade", "properties", "update_type")
	githubRunPins       = api.MustLimit("GitHubDependencyRunRecord", "properties", "pins", "maxItems")
	githubRunImage      = api.MustPattern("GitHubDependencyRunPin", "properties", "image")
	githubRunCurrent    = api.MustPattern("GitHubDependencyRunPin", "properties", "current")
	githubRunOffer      = api.MustPattern("GitHubDependencyRunPin", "properties", "offers", "items")
	githubRunOffers     = api.MustLimit("GitHubDependencyRunPin", "properties", "offers", "maxItems")
	githubRunSkipped    = api.MustPattern("GitHubDependencyRunPin", "properties", "skipped")
)

// GitHubDependencyRunRecord is one owner's run: handed off, or as root
// reported it, with each branch and Compose pin its report names. ExitCode
// is null until the run has finished.
type GitHubDependencyRunRecord struct {
	Owner        string              `json:"owner"`
	Repositories []string            `json:"repositories"`
	Outcome      string              `json:"outcome"`
	ExitCode     *int                `json:"exit_code"`
	StartedAt    string              `json:"started_at"`
	FinishedAt   string              `json:"finished_at"`
	Branches     []host.BranchReport `json:"branches"`
	Pins         []host.PinReport    `json:"pins"`
}

func (r *Registry) admitGitHubDependencyRun() {
	r.reader(runtime.ResourceKindGitHubDependencyRun, r.githubDependencyRuns)
	// What HQ planned and what root reported are the sources, not a read of
	// GitHub: with neither there is nothing to say.
	r.readsOnlyHeld(runtime.ResourceKindGitHubDependencyRun, func() bool {
		return len(r.Updates.Owners) > 0 || r.Env.DependencyRun != ""
	})
}

// githubDependencyRuns reports root's result when it is newer than the
// latest run HQ holds, and hands off a run when the plan says one is due.
// With neither, HQ keeps what it holds. A due run is handed off even past a
// result refused, since only root's next run replaces that result.
func (r *Registry) githubDependencyRuns(ctx context.Context) ([]any, error) {
	plan := r.Updates
	if err := checkDependencyPlan(plan); err != nil {
		return nil, err
	}
	due := plan.Due && len(plan.Owners) > 0
	records := []any{}
	result, err := readDependencyRunResult(r.Env.DependencyRun, plan.LastStartedAt)
	if err != nil && !due {
		return nil, err
	}
	if err != nil {
		refuse(ctx, runtime.PartWhole, "", "", err)
	}
	if result != nil {
		started, finished := result.StartedAt.UTC().Format(time.RFC3339), result.FinishedAt.UTC().Format(time.RFC3339)
		for _, run := range result.Runs {
			records = append(records, GitHubDependencyRunRecord{
				Owner: run.Owner, Repositories: run.Repositories, Outcome: run.Outcome, ExitCode: &run.ExitCode,
				StartedAt: started, FinishedAt: finished, Branches: run.Branches, Pins: run.Pins,
			})
		}
	}
	if due {
		handed, err := r.handOffDependencyRuns(ctx, plan)
		if err != nil {
			return nil, err
		}
		for _, record := range handed {
			records = append(records, record)
		}
	}
	if len(records) == 0 {
		return nil, errCarried
	}
	return records, nil
}

// newerThan is whether started is after held; nothing held is older than any run.
func newerThan(started time.Time, held string) bool {
	if held == "" {
		return true
	}
	before, err := time.Parse(time.RFC3339Nano, held)
	return err != nil || started.After(before)
}

// checkDependencyPlan refuses a plan naming an owner or a repository that is
// not GitHub's, or a repository under another owner: one token is one
// account. Branches are Renovate's for every repository it is given, so an
// owner that names any names one repository.
func checkDependencyPlan(plan runtime.DependencyUpdatesPlan) error {
	for _, owner := range plan.Owners {
		if err := checkRunRepositories(owner.Owner, owner.Repositories); err != nil {
			return err
		}
		if len(owner.Branches) > 0 && len(owner.Repositories) != 1 {
			return &ProviderError{Message: owner.Owner + " names branches across more than one repository"}
		}
		for _, branch := range owner.Branches {
			if !githubRunBranch.MatchString(branch) || strings.Contains(branch, "..") {
				return &ProviderError{Message: fmt.Sprintf("%q is not a branch Renovate names", branch)}
			}
		}
	}
	return nil
}

func checkRunRepositories(owner string, repositories []string) error {
	if !githubRunOwner.MatchString(owner) {
		return &ProviderError{Message: fmt.Sprintf("%q is not a GitHub account", owner)}
	}
	if len(repositories) == 0 {
		return &ProviderError{Message: owner + " names no repository"}
	}
	for _, name := range repositories {
		if !githubRunRepository.MatchString(name) || !strings.HasPrefix(name, owner+"/") {
			return &ProviderError{Message: fmt.Sprintf("%q is not a repository of %s", name, owner)}
		}
	}
	return nil
}

// handOffDependencyRuns hands off the planned run, answering a record per
// owner handed off. Without HQ_CONTROLLER_OUT root has given this pass
// nowhere to hand to, so nothing is minted. An owner the App is not installed
// on, or whose token GitHub refuses, is refused alone; when every owner is,
// the read fails.
func (r *Registry) handOffDependencyRuns(ctx context.Context, plan runtime.DependencyUpdatesPlan) ([]GitHubDependencyRunRecord, error) {
	if r.Env.Out == "" {
		r.Commands.logger().Warn("a dependency update run is due, but this pass was given no HQ_CONTROLLER_OUT to hand it to root through",
			slog.String("event", "controller.dependency_run.skipped"))
		return nil, nil
	}
	c, err := r.githubConnection("")
	if err != nil {
		return nil, err
	}
	started := r.Now().UTC().Format(time.RFC3339)
	handed, err := r.handOffGrant(ctx, c, host.DependencyUpdates.Name, plan.Owners, githubRenovate, func(owner string, err error) {
		refuse(ctx, runtime.PartWhole, c.ref, owner, err)
	})
	if err != nil {
		return nil, err
	}
	records := make([]GitHubDependencyRunRecord, len(handed))
	for i, owner := range handed {
		records[i] = GitHubDependencyRunRecord{Owner: owner.Owner, Repositories: owner.Repositories, Outcome: dependencyHandedOff, StartedAt: started, Branches: []host.BranchReport{}, Pins: []host.PinReport{}}
	}
	return records, nil
}

// errDependencyResult is a result file that is not root's account of a run.
var errDependencyResult = &ProviderError{Message: "the dependency update result is not a run's result"}

// readDependencyRunResult is root's result at path, or nil when root gave
// none or HQ holds a run as new. A new one in anything but the shape root
// writes (host.DependencyRun) is refused, naming no line of it; one HQ holds
// is never judged again, so a release that changes the shape is not refused
// the result an earlier release wrote.
func readDependencyRunResult(path, held string) (*host.DependencyRun, error) {
	if path == "" {
		return nil, nil
	}
	file, err := os.Open(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, &ProviderError{Message: "the dependency update result cannot be read", Err: err}
	}
	defer file.Close()
	data, err := io.ReadAll(io.LimitReader(file, dependencyRunMaxBytes+1))
	if err != nil {
		return nil, &ProviderError{Message: "the dependency update result cannot be read", Err: err}
	}
	if len(data) > dependencyRunMaxBytes {
		return nil, errDependencyResult
	}
	var begun struct {
		StartedAt time.Time `json:"started_at"`
	}
	if err := jsonv2.Unmarshal(data, &begun); err != nil {
		return nil, errDependencyResult
	}
	if !newerThan(begun.StartedAt, held) {
		return nil, nil
	}
	var result host.DependencyRun
	if err := jsonv2.Unmarshal(data, &result, jsonv2.RejectUnknownMembers(true)); err != nil || result.Version != host.DependencyRunV1 || result.FinishedAt.Before(result.StartedAt) {
		return nil, errDependencyResult
	}
	for _, run := range result.Runs {
		finishedRun := run.Outcome != dependencyHandedOff && githubRunOutcome.MatchString(run.Outcome)
		if checkRunRepositories(run.Owner, run.Repositories) != nil || !finishedRun || !reportedBranches(run) || !reportedPins(run) {
			return nil, errDependencyResult
		}
	}
	return &result, nil
}

// reportedPins is whether each Compose pin run reports is one of its
// repositories', in the shape the record holds, within the record's bounds.
// A result from before root kept pins names none.
func reportedPins(run host.OwnerRun) bool {
	if len(run.Pins) > githubRunPins {
		return false
	}
	for _, pin := range run.Pins {
		ours := slices.ContainsFunc(run.Repositories, func(name string) bool { return strings.EqualFold(name, pin.Repository) })
		shaped := githubRunImage.MatchString(pin.Image) && githubRunCurrent.MatchString(pin.Current) && githubRunSkipped.MatchString(pin.Skipped) && len(pin.Offers) <= githubRunOffers
		offered := !slices.ContainsFunc(pin.Offers, func(offer string) bool { return !githubRunOffer.MatchString(offer) })
		if !ours || !shaped || !offered {
			return false
		}
	}
	return true
}

// reportedBranches is whether each branch run reports is one of its
// repositories', in the shape the record holds, within the record's bounds.
func reportedBranches(run host.OwnerRun) bool {
	if run.Branches == nil || len(run.Branches) > githubRunBranches {
		return false
	}
	for _, branch := range run.Branches {
		ours := slices.ContainsFunc(run.Repositories, func(name string) bool { return strings.EqualFold(name, branch.Repository) })
		shaped := githubRunBranch.MatchString(branch.Branch) && githubRunResult.MatchString(branch.Result) && branch.Upgrades != nil && len(branch.Upgrades) <= githubRunUpgrades
		if !ours || !shaped || (branch.PullRequest != nil && *branch.PullRequest < 1) {
			return false
		}
		for _, upgrade := range branch.Upgrades {
			if !githubRunImageMoved.MatchString(upgrade.Image) || !githubRunTag.MatchString(upgrade.Tag) || !githubRunDigest.MatchString(upgrade.Digest) || !githubRunUpdateType.MatchString(upgrade.UpdateType) {
				return false
			}
		}
	}
	return true
}
