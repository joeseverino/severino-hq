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
	if !(&githubRepository{r: r, name: spec.Repository}).optedIn() {
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalNotPlanned, "HQ's update plan does not name "+spec.Repository+".")
	}
	g, err := r.githubInstalledOn(ctx, spec.Repository)
	if _, absent := errors.AsType[notInstalled](err); absent {
		return Result{}, proposalRefused(runtime.GitHubProposalRefusalNotInstalled, err.Error())
	}
	if err != nil {
		return Result{}, err
	}
	if err := g.writesAs(ctx, githubMergeWrite); err != nil {
		return Result{}, err
	}
	open, err := g.openFrom(ctx, spec.Branch)
	if err != nil {
		return Result{}, err
	}
	if len(open) > 0 {
		status := runtime.GitHubProposalStatus{Number: open[0].Number, HeadSha: open[0].Head.Sha, URL: open[0].HTMLURL}
		return Result{Status: status, Message: "Already proposed as " + spec.Repository + "#" + strconv.Itoa(status.Number) + "."}, nil
	}
	described, err := json200(g.api.ReposGetWithResponse(ctx, g.owner, g.repo))
	if err != nil {
		return Result{}, err
	}
	base := described.DefaultBranch
	if base == "" || base == spec.Branch {
		return Result{}, &ProviderError{Message: "a proposed change is never written to " + spec.Repository + "'s default branch"}
	}
	head, err := json200(g.api.ReposGetCommitWithResponse(ctx, g.owner, g.repo, base))
	if err != nil {
		return Result{}, err
	}
	file, err := json200(g.api.ReposGetContentWithResponse(ctx, g.owner, g.repo, spec.Path, &githubapi.ReposGetContentParams{Ref: &head.Sha}))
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
	if err := g.branched(ctx, spec.Branch, head.Sha); err != nil {
		return Result{}, err
	}
	commit, err := g.committed(ctx, spec.Branch, head.Sha, spec.Path, edited, spec.Title, asked.Body)
	if err != nil {
		return Result{}, err
	}
	opened, err := json201(g.create(ctx, spec.Branch, base, spec.Title, asked.Body))
	if err != nil {
		return Result{}, err
	}
	// The commit as GitHub made it, which HQ merges only while it heads the
	// pull request: a push to the branch after it is never merged unseen.
	status := runtime.GitHubProposalStatus{Number: opened.Number, HeadSha: opened.Head.Sha, Committed: commit, URL: opened.HTMLURL}
	return Result{Changed: true, Status: status, Message: "Proposed as " + spec.Repository + "#" + strconv.Itoa(status.Number) + "."}, nil
}

// proposalRefused is a refusal whose status names why.
func proposalRefused(why runtime.GitHubProposalRefusal, message string) error {
	return &ProviderError{Message: message, Status: runtime.GitHubProposalStatus{Refused: &why}}
}

// openFrom is the pull request open from branch, if one is.
func (g *githubRepository) openFrom(ctx context.Context, branch string) ([]githubapi.PullRequestSimple, error) {
	return json200(g.api.PullsListWithResponse(ctx, g.owner, g.repo, &githubapi.PullsListParams{State: new(githubapi.PullsListParamsStateOpen), Head: new(g.owner + ":" + branch), PerPage: new(1)}))
}

// branched starts branch at the commit onto, moved there where an earlier
// change left it, so it holds one change alone.
func (g *githubRepository) branched(ctx context.Context, branch, onto string) error {
	_, err := json201(g.api.GitCreateRefWithResponse(ctx, g.owner, g.repo, githubapi.GitCreateRefJSONRequestBody{Ref: "refs/heads/" + branch, Sha: onto}))
	if httpStatus(err) == http.StatusUnprocessableEntity {
		_, err = json200(g.api.GitUpdateRefWithResponse(ctx, g.owner, g.repo, "heads/"+branch, githubapi.GitUpdateRefJSONRequestBody{Sha: onto, Force: true}))
	}
	return err
}

// githubCommitMutation is a commit GitHub signs, refused where the branch is
// not at expectedHeadOid, so a push under it is never built on.
const githubCommitMutation = `mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}`

// committed writes one file on branch as one commit onto the commit onto.
func (g *githubRepository) committed(ctx context.Context, branch, onto, path string, content []byte, headline, body string) (string, error) {
	token, err := g.tokenFor(ctx, githubMergeWrite)
	if err != nil {
		return "", err
	}
	made, unanswered, err := githubQuery[struct {
		CreateCommitOnBranch struct {
			Commit struct {
				Oid string `json:"oid"`
			} `json:"commit"`
		} `json:"createCommitOnBranch"`
	}](ctx, g.r, token, githubCommitMutation, map[string]any{"input": map[string]any{
		"branch":          map[string]string{"repositoryNameWithOwner": g.name, "branchName": branch},
		"expectedHeadOid": onto,
		"message":         map[string]string{"headline": headline, "body": body},
		"fileChanges":     map[string]any{"additions": []map[string]string{{"path": path, "contents": base64.StdEncoding.EncodeToString(content)}}},
	}}, "commit")
	commit := made.CreateCommitOnBranch.Commit.Oid
	if err == nil && (len(unanswered) > 0 || commit == "") {
		err = githubUnread("commit on "+branch, unanswered)
	}
	return commit, err
}

func (g *githubRepository) create(ctx context.Context, branch, base, title, body string) (*githubapi.PullsCreateReply, error) {
	return g.api.PullsCreateWithResponse(ctx, g.owner, g.repo, githubapi.PullsCreateJSONRequestBody{Title: title, Head: branch, Base: base, Body: body})
}
