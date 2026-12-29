package providers

import (
	"context"
	"errors"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A pull request merged at the head a person approved: one squash merge
// under a token for its repository alone, naming that head, so GitHub
// refuses it once the branch moved. A refusal reports why, in the words
// GitHubMergeRefusal declares.

// githubMergeWrite is what the App's token of a change to git holds: Contents
// write for its branch, its commit and its merge, Pull requests write to open
// and close its pull request.
var githubMergeWrite = githubapi.AppPermissions{Contents: githubapi.AppPermissionsContentsWrite, PullRequests: githubapi.AppPermissionsPullRequestsWrite}

// githubMergeQuery asks what the merge is judged by, the checks as the reading
// an approval was judged by asks for them: commit statuses among them, such as
// Renovate's stability days.
const githubMergeQuery = `query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name target { oid } }
    pullRequest(number: $number) { isCrossRepository merged mergeCommit { oid } headRefOid baseRefName ` + githubRollup + ` }
  }
}`

// githubOntoQuery asks what the default branch held as a merge was made: the
// first parent of the commit it made.
const githubOntoQuery = `query($owner: String!, $name: String!, $merged: String!) {
  repository(owner: $owner, name: $name) { object(expression: $merged) { ... on Commit { parents(first: 1) { nodes { oid } } } } }
}`

// mergedAs is what a merge that made sha reports. The merge stands whatever
// this read says, so a parent it cannot read is left unsaid, never a failure.
func (g *githubRepository) mergedAs(ctx context.Context, sha string) runtime.GitHubPullRequestStatus {
	status := runtime.GitHubPullRequestStatus{MergeSha: sha}
	made, err := queried[struct {
		Object struct {
			Parents githubHistory `json:"parents"`
		} `json:"object"`
	}](ctx, g, githubRead, githubOntoQuery, map[string]any{"merged": sha}, "merge commit")
	if err == nil && len(made.Object.Parents.Nodes) > 0 {
		status.Onto = made.Object.Parents.Nodes[0].Oid
	}
	return status
}

type githubOid struct {
	Oid string `json:"oid"`
}

// githubMerging is what githubMergeQuery answers of the repository.
type githubMerging struct {
	DefaultBranchRef struct {
		Name   string    `json:"name"`
		Target githubOid `json:"target"`
	} `json:"defaultBranchRef"`
	PullRequest struct {
		IsCrossRepository bool             `json:"isCrossRepository"`
		Merged            bool             `json:"merged"`
		MergeCommit       githubOid        `json:"mergeCommit"`
		HeadRefOid        string           `json:"headRefOid"`
		BaseRefName       string           `json:"baseRefName"`
		StatusCheckRollup githubRollupPage `json:"statusCheckRollup"`
	} `json:"pullRequest"`
}

// githubMerge merges the pull request at its approved head, once every check
// on that head is read and has passed, from the repository's own branch and
// only where HQ may propose one (gitHostOf). The security boundary of a merge
// is here, whatever HQ approved: one it cannot tell of (a query GitHub refused in
// any part, more checks than one page holds, none at all) merges nothing. One
// GitHub already merged at that head is the answer.
func (r *Registry) githubMerge(ctx context.Context, spec runtime.GitHubPullRequestSpec, _ Object) (Result, error) {
	asked, err := runtime.AskedFrom(ctx, runtime.Pending_Input.AsMergeInput)
	if err != nil {
		return Result{}, err
	}
	if asked == nil || asked.Body == "" {
		return Result{}, &ProviderError{Message: "HQ said nothing of this merge, so nothing was merged"}
	}
	which := spec.Repository + "#" + strconv.Itoa(spec.Number)
	git, err := r.gitHostOf(ctx, spec.Repository)
	of, github := git.(*githubRepository)
	if err == nil && !github {
		err = notPlanned(spec.Repository) // Another host's is not in the plan.
	}
	if _, unnamed := errors.AsType[notPlanned](err); unnamed {
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalNotPlanned, err.Error())
	}
	if _, absent := errors.AsType[notInstalled](err); absent {
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalNotInstalled, err.Error())
	}
	if err != nil {
		return Result{}, err
	}
	found, err := queried[githubMerging](ctx, of, githubPullStatesRead, githubMergeQuery, map[string]any{"number": spec.Number}, "merge")
	if err != nil {
		return Result{}, err
	}
	// Only onto the default branch, which the host applies from: a pull
	// request retargeted since it was approved merges nowhere.
	pull, head := found.PullRequest, short(spec.HeadSha, 7)
	if found.DefaultBranchRef.Name == "" || pull.BaseRefName != found.DefaultBranchRef.Name {
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalNotDefaultBranch, which+" is open against "+pull.BaseRefName+", not "+spec.Repository+"'s default branch.")
	}
	if pull.IsCrossRepository {
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalFromFork, which+" comes from a fork of "+spec.Repository+".")
	}
	moved := mergeRefused(runtime.GitHubMergeRefusalHeadMoved, which+" moved past the approved head "+head+".")
	if pull.HeadRefOid != spec.HeadSha {
		return Result{}, moved
	}
	// A merge whose report never reached HQ is asked for again.
	if pull.Merged && pull.MergeCommit.Oid != "" {
		return Result{Status: of.mergedAs(ctx, pull.MergeCommit.Oid), Message: which + " is merged as " + short(pull.MergeCommit.Oid, 7) + "."}, nil
	}
	checks, _ := pull.StatusCheckRollup.checks(spec.HeadSha)
	if failing := checksFailing(checks); len(failing) > 0 {
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalChecksFailing, which+" fails its checks: "+strings.Join(failing, ", ")+".")
	}
	if pull.StatusCheckRollup.Contexts.PageInfo.HasNextPage {
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalChecksPending, which+" has more checks at "+head+" than HQ reads.")
	}
	if !checksEnded(checks) {
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalChecksPending, which+" has no passing checks at "+head+" yet.")
	}
	merged, answer, err := of.squash(ctx, gitProposal{Number: spec.Number, Commit: spec.HeadSha}, "", asked.Body)
	switch answer {
	case squashMoved:
		return Result{}, moved
	case squashNotYet:
		return Result{}, mergeRefused(runtime.GitHubMergeRefusalNotMergeable, "GitHub cannot merge "+which+" as it stands.")
	}
	if err != nil {
		return Result{}, err
	}
	return Result{Changed: true, Status: of.mergedAs(ctx, merged), Message: "Merged " + which + " as " + short(merged, 7) + "."}, nil
}

// mergeRefused is a refusal whose status names why.
func mergeRefused(why runtime.GitHubMergeRefusal, message string) error {
	return &ProviderError{Message: message, Status: runtime.GitHubPullRequestStatus{Refused: &why}}
}
