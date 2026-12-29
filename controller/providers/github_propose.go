package providers

import (
	"context"
	"errors"
	"path"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A Compose file edit proposed as a pull request: one commit of one file on
// a branch of HQ's own, under a token for its repository alone holding the
// merge's permissions. What it may write, whatever HQ asks:
//
//   - only a repository HQ's update plan names, the repositories the host's
//     dependency update grant covers;
//   - only the one Compose file its spec names, compose/<app>/<file>;
//   - only the keys and values HQ's hardening changes write, and no power the
//     service's own file does not give it (compose_powers.go);
//   - only a branch under GitHubPullBranchProposal, so never the default
//     branch, which it reads and opens the pull request against;
//   - one pull request per branch: while one is open from it, asking again
//     answers that one and writes nothing, so its status names no commit of
//     its own.

// githubPropose opens the pull request a proposal names, or answers the one
// already open from its branch.
func (r *Registry) githubPropose(ctx context.Context, spec runtime.GitHubProposalSpec, _ Object) (Result, error) {
	asked, err := runtime.AskedFrom(ctx, runtime.Pending_Input.AsProposeInput)
	if err != nil {
		return Result{}, err
	}
	if asked == nil || asked.Body == "" {
		return Result{}, &ProviderError{Message: "HQ said nothing of this change, so nothing was proposed"}
	}
	prefix := string(runtime.GitHubPullBranchProposal)
	if !strings.HasPrefix(spec.Branch, prefix) || len(spec.Branch) == len(prefix) || strings.Contains(spec.Branch, "..") {
		return Result{}, &ProviderError{Message: "a proposed change's branch is one of HQ's own, under " + prefix}
	}
	if _, ok := composeApp(spec.Path); !ok {
		return Result{}, &ProviderError{Message: spec.Path + " is not an app's Compose file"}
	}
	git, err := r.gitHostOf(ctx, spec.Repository)
	if _, unnamed := errors.AsType[notPlanned](err); unnamed {
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalNotPlanned, err.Error())
	}
	if _, absent := errors.AsType[notInstalled](err); absent {
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalNotInstalled, err.Error())
	}
	if err != nil {
		return Result{}, err
	}
	open, err := git.open(ctx, spec.Branch)
	if err != nil {
		return Result{}, err
	}
	if open != nil {
		return Result{Status: runtime.GitHubProposalStatus{Number: open.Number, HeadSha: open.Head, URL: open.URL}, Message: "Already proposed as " + spec.Repository + "#" + strconv.Itoa(open.Number) + "."}, nil
	}
	held, err := git.head(ctx, path.Dir(spec.Path), spec.Path)
	if err != nil {
		return Result{}, err
	}
	if held.Branch == spec.Branch {
		return Result{}, &ProviderError{Message: "a proposed change is never written to " + spec.Repository + "'s default branch"}
	}
	content, err := held.Files.files()[path.Base(spec.Path)].whole(spec.Path)
	if err != nil {
		return Result{}, err
	}
	edited, err := composeEdit([]byte(content), spec.Service, spec.Set, spec.Remove, spec.ReadOnly)
	switch {
	case errors.Is(err, errNoService):
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalNoService, spec.Path+" declares no service "+spec.Service+" HQ can edit.")
	case errors.Is(err, errUnchanged):
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalUnchanged, spec.Path+" already says what the change sets.")
	case err != nil:
		return Result{}, &ProviderError{Message: "HQ could not edit " + spec.Path + ": " + err.Error()}
	}
	made, err := git.propose(ctx, gitChange{On: held, Branch: spec.Branch, Path: spec.Path, Title: spec.Title, Body: asked.Body, Content: edited})
	if err != nil {
		return Result{}, err
	}
	// The commit as it was made, which HQ merges only while it heads the
	// pull request: a push to the branch after it is never merged unseen.
	status := runtime.GitHubProposalStatus{Number: made.Number, HeadSha: made.Head, Committed: made.Commit, URL: made.URL}
	return Result{Changed: true, Status: status, Message: "Proposed as " + spec.Repository + "#" + strconv.Itoa(status.Number) + "."}, nil
}

// proposalRefused is a refusal whose status names why.
func proposalRefused(why runtime.GitHubProposalRefusal, message string) error {
	return &ProviderError{Message: message, Status: runtime.GitHubProposalStatus{Refused: &why}}
}
