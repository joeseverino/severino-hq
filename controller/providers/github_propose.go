package providers

import (
	"context"
	"encoding/base64"
	"errors"
	"net/http"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A Compose file edit proposed as a pull request: one commit of one file on
// a branch of HQ's own, under a token for its repository alone holding the
// merge's permissions. What it may write, whatever HQ asks:
//
//   - only a repository HQ's update plan names, the repositories the host's
//     dependency update grant covers;
//   - only the one Compose file its spec names, compose/<app>/<file>;
//   - only a branch under GitHubPullBranchProposal, so never the default
//     branch, which it reads and opens the pull request against;
//   - one pull request per branch: while one is open from it, asking again
//     answers that one and writes nothing, so its status names no commit of
//     its own.

// GitHubProposalSpec is a github.proposal declaration.
type GitHubProposalSpec = runtime.GitHubProposalSpec

// githubPropose opens the pull request a proposal names, or answers the one
// already open from its branch.
func (r *Registry) githubPropose(ctx context.Context, spec GitHubProposalSpec, _ Object, apply bool) (Result, error) {
	prefix := string(runtime.GitHubPullBranchProposal)
	if !strings.HasPrefix(spec.Branch, prefix) || len(spec.Branch) == len(prefix) || strings.Contains(spec.Branch, "..") {
		return Result{}, &ProviderError{Message: "a proposed change's branch is one of HQ's own, under " + prefix}
	}
	if _, ok := composeApp(spec.Path); !ok {
		return Result{}, &ProviderError{Message: spec.Path + " is not an app's Compose file"}
	}
	owner, repo, err := githubRepositoryName(spec.Repository)
	if err != nil {
		return Result{}, err
	}
	if !(&githubRepository{r: r, name: spec.Repository}).optedIn() {
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalNotPlanned, "HQ's update plan does not name "+spec.Repository+".")
	}
	if !apply {
		return Result{Changed: true, Message: "Would propose a change to " + spec.Path + " in " + spec.Repository + "."}, nil
	}
	c, err := r.githubConnection("")
	if err != nil {
		return Result{}, err
	}
	if _, err := r.githubInstallation(ctx, c, owner, repo); err != nil {
		if httpStatus(err) == http.StatusNotFound {
			return Result{}, proposalRefused(runtime.GitHubProposalRefusalNotInstalled, "The GitHub App is not installed on "+spec.Repository+".")
		}
		return Result{}, err
	}
	api := r.githubAs(ctx, c, []string{spec.Repository}, githubMergeWrite)
	open, err := json200(api.PullsListWithResponse(ctx, owner, repo, &githubapi.PullsListParams{State: new(githubapi.PullsListParamsStateOpen), Head: new(owner + ":" + spec.Branch), PerPage: new(1)}))
	if err != nil {
		return Result{}, err
	}
	if len(open) > 0 {
		status := runtime.GitHubProposalStatus{Number: open[0].Number, HeadSha: open[0].Head.Sha, URL: open[0].HTMLURL}
		return Result{Status: status, Message: "Already proposed as " + spec.Repository + "#" + strconv.Itoa(status.Number) + "."}, nil
	}
	described, err := json200(api.ReposGetWithResponse(ctx, owner, repo))
	if err != nil {
		return Result{}, err
	}
	base := described.DefaultBranch
	if base == "" || base == spec.Branch {
		return Result{}, &ProviderError{Message: "a proposed change is never written to " + spec.Repository + "'s default branch"}
	}
	head, err := json200(api.ReposGetCommitWithResponse(ctx, owner, repo, base))
	if err != nil {
		return Result{}, err
	}
	file, err := json200(api.ReposGetContentWithResponse(ctx, owner, repo, spec.Path, &githubapi.ReposGetContentParams{Ref: &head.Sha}))
	if err != nil {
		return Result{}, err
	}
	content, err := base64.StdEncoding.DecodeString(strings.ReplaceAll(file.Content, "\n", ""))
	if err != nil || file.Encoding != "base64" || file.Sha == "" {
		return Result{}, &ProviderError{Message: spec.Path + " is not a file GitHub sent whole"}
	}
	edited, err := composeEdit(content, spec.Service, spec.Set, spec.Remove)
	switch {
	case errors.Is(err, errNoService):
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalNoService, spec.Path+" declares no service "+spec.Service+" HQ can edit.")
	case errors.Is(err, errUnchanged):
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalUnchanged, spec.Path+" already says what the change sets.")
	case err != nil:
		return Result{}, &ProviderError{Message: "HQ could not edit " + spec.Path + ": " + err.Error()}
	}
	// The branch starts at the default branch's head, moved there where a
	// pull request from it was closed, so it holds this one commit alone.
	_, err = json201(api.GitCreateRefWithResponse(ctx, owner, repo, githubapi.GitCreateRefJSONRequestBody{Ref: "refs/heads/" + spec.Branch, Sha: head.Sha}))
	if httpStatus(err) == http.StatusUnprocessableEntity {
		_, err = json200(api.GitUpdateRefWithResponse(ctx, owner, repo, "heads/"+spec.Branch, githubapi.GitUpdateRefJSONRequestBody{Sha: head.Sha, Force: true}))
	}
	if err != nil {
		return Result{}, err
	}
	commit := githubapi.ReposCreateOrUpdateFileContentsJSONRequestBody{Message: spec.Title, Content: base64.StdEncoding.EncodeToString(edited), Sha: file.Sha, Branch: spec.Branch}
	written, err := json200(api.ReposCreateOrUpdateFileContentsWithResponse(ctx, owner, repo, spec.Path, commit))
	if err != nil {
		return Result{}, err
	}
	// The contents API commits onto whatever heads the branch, so a push
	// between the reset and the commit would sit under HQ's: its one parent
	// is the default branch's head, or no pull request opens.
	if parents := written.Commit.Parents; len(parents) != 1 || parents[0].Sha != head.Sha {
		return Result{}, &ProviderError{Message: spec.Branch + " moved before HQ's commit landed on it, so HQ opened no pull request."}
	}
	opened, err := json201(api.PullsCreateWithResponse(ctx, owner, repo, githubapi.PullsCreateJSONRequestBody{Title: spec.Title, Head: spec.Branch, Base: base, Body: spec.Body}))
	if err != nil {
		return Result{}, err
	}
	// The commit as GitHub made it, which HQ merges only while it heads the
	// pull request: a push to the branch after it is never merged unseen.
	status := runtime.GitHubProposalStatus{Number: opened.Number, HeadSha: opened.Head.Sha, Committed: written.Commit.Sha, URL: opened.HTMLURL}
	return Result{Changed: true, Status: status, Message: "Proposed as " + spec.Repository + "#" + strconv.Itoa(status.Number) + "."}, nil
}

// proposalRefused is a refusal whose status names why.
func proposalRefused(why runtime.GitHubProposalRefusal, message string) error {
	return &ProviderError{Message: message, Status: runtime.GitHubProposalStatus{Refused: why}}
}
