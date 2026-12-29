package providers

import (
	"context"
	"fmt"
	"log/slog"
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

// dependencyHandedOff is a run's outcome before root reports one.
const dependencyHandedOff = "handed_off"

var (
	githubRunBranch = api.MustPattern("Branch", "properties", "branch")
)

func (r *Registry) admitGitHubDependencyRun() {
	read(r, runtime.ResourceKindGitHubDependencyRun, r.githubDependencyRuns)
	// What HQ planned and what root reported are the sources, not a read of
	// GitHub: with neither there is nothing to say.
	r.readsOnlyHeld(runtime.ResourceKindGitHubDependencyRun, func(ctx context.Context) bool {
		return len(planOf(ctx).DependencyUpdates.Owners) > 0 || host.Holds(r.Env.Held, string(runtime.ResourceKindGitHubDependencyRun))
	})
}

// githubDependencyRuns reports root's result when it is newer than the
// latest run HQ holds, and hands off a run when the plan says one is due.
// With neither, HQ keeps what it holds. A due run is handed off even past a
// result refused, since only root's next run replaces that result.
func (r *Registry) githubDependencyRuns(ctx context.Context) ([]runtime.GitHubDependencyRunRecord, error) {
	plan := planOf(ctx).DependencyUpdates
	if err := checkDependencyPlan(plan); err != nil {
		return nil, err
	}
	due := plan.Due && len(plan.Owners) > 0
	records, err := r.lastDependencyRun(plan.LastStartedAt)
	if err != nil && !due {
		return nil, err
	}
	if err != nil {
		refuse(ctx, runtime.PartWhole, "", "", err)
	}
	if due {
		handed, err := r.handOffDependencyRuns(ctx, plan)
		if err != nil {
			return nil, err
		}
		records = append(records, handed...)
	}
	if len(records) == 0 {
		return nil, errCarried
	}
	return records, nil
}

// lastDependencyRun is root's result, once there is one and it is newer than
// the run HQ holds as started at held.
func (r *Registry) lastDependencyRun(held string) ([]runtime.GitHubDependencyRunRecord, error) {
	kind := string(runtime.ResourceKindGitHubDependencyRun)
	if !host.Holds(r.Env.Held, kind) {
		return nil, nil
	}
	records, err := host.ReadHeld[runtime.GitHubDependencyRunRecord](r.Env.Held, kind)
	return slices.DeleteFunc(records, func(record runtime.GitHubDependencyRunRecord) bool {
		return !newerThan(record.StartedAt, held)
	}), err
}

// newerThan is whether started is after held; nothing held is older than any run.
func newerThan(started, held string) bool {
	before, err := time.Parse(time.RFC3339Nano, held)
	if err != nil {
		return true
	}
	began, err := time.Parse(time.RFC3339Nano, started)
	return err != nil || began.After(before)
}

// checkDependencyPlan refuses a plan naming an owner or a repository that is
// not GitHub's, or a repository under another owner: one token is one
// account. Branches are Renovate's for every repository it is given, so an
// owner that names any names one repository.
func checkDependencyPlan(plan runtime.DependencyUpdatesPlan) error {
	for _, owner := range plan.Owners {
		if named, err := repositoriesOwner(owner.Repositories); err != nil {
			return err
		} else if named != owner.Owner {
			return &ProviderError{Message: fmt.Sprintf("%q are not repositories of %q", owner.Repositories, owner.Owner)}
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

// repositoriesOwner is the one account repositories are under. Any a hand-off
// would be refused for (host.RepositoriesOwner) is refused before a token is
// minted, and so is one not in lowercase, as HQ takes a run's record.
func repositoriesOwner(repositories []string) (string, error) {
	owner, err := host.RepositoriesOwner(repositories)
	if err != nil || slices.ContainsFunc(repositories, func(name string) bool { return name != strings.ToLower(name) }) {
		return "", &ProviderError{Message: fmt.Sprintf("%q are not one GitHub account's repositories, in lowercase", repositories), Err: err}
	}
	return owner, nil
}

// handOffDependencyRuns hands off the planned run, answering a record per
// owner handed off. Without HQ_CONTROLLER_OUT root has given this pass
// nowhere to hand to, so nothing is minted. An owner the App is not installed
// on, or whose token GitHub refuses, is refused alone; when every owner is,
// the read fails.
func (r *Registry) handOffDependencyRuns(ctx context.Context, plan runtime.DependencyUpdatesPlan) ([]runtime.GitHubDependencyRunRecord, error) {
	if r.Env.Out == "" {
		r.Commands.logger().Warn("a dependency update run is due, but this pass was given no HQ_CONTROLLER_OUT to hand it to root through",
			slog.String("event", "controller.dependency_run.skipped"))
		for _, owner := range plan.Owners {
			leave(ctx, owner.Repositories...)
		}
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
	records := make([]runtime.GitHubDependencyRunRecord, len(handed))
	for i, owner := range handed {
		records[i] = runtime.GitHubDependencyRunRecord{Owner: owner.Owner, Repositories: owner.Repositories, Outcome: dependencyHandedOff, StartedAt: started, Branches: []runtime.Branch{}}
	}
	return records, nil
}
