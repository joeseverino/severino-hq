package providers

import (
	"context"
	"encoding/base64"
	"fmt"
	"net/http"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// GitHub as the host of a repository HQ changes (gitHost).

// githubContentsRead is what the token handed to a server holds.
var githubContentsRead = githubapi.AppPermissions{Contents: githubapi.AppPermissionsContentsRead}

// githubBlob asks for a file as gitBlob holds it.
const githubBlob = `... on Blob { oid text isTruncated }`

// githubFiles asks a repository for every file of a folder and of each folder
// in it, by the variable that names it as COMMIT:FOLDER. A folder the commit
// does not hold is null, where a commit's own file(path:) is an error.
func githubFiles(folder string) string {
	return `object(expression: ` + folder + `) { ... on Tree { entries { name object { ` + githubBlob + ` ... on Tree { entries { name object { ` + githubBlob + ` } } } } } } }`
}

func (g *githubRepository) head(ctx context.Context, folder, path string) (gitHead, error) {
	now, err := queried[struct {
		DefaultBranchRef struct {
			Name   string `json:"name"`
			Target struct {
				Oid     string        `json:"oid"`
				History githubHistory `json:"history"`
			} `json:"target"`
		} `json:"defaultBranchRef"`
	}](ctx, g, githubMergeWrite, `query($owner: String!, $name: String!, $path: String!) {
  repository(owner: $owner, name: $name) { defaultBranchRef { name target { ... on Commit {
    oid
    history(first: 1, path: $path) { nodes { oid associatedPullRequests(first: 1) { nodes { number url title mergedAt mergeCommit { oid } } } } }
  } } } }
}`, map[string]any{"path": path}, "default branch")
	base := now.DefaultBranchRef
	if err == nil && (base.Name == "" || base.Target.Oid == "") {
		err = &ProviderError{Message: "GitHub named no default branch of " + g.name}
	}
	if err != nil {
		return gitHead{}, err
	}
	held, err := queried[struct {
		Files gitEntries[gitFolder] `json:"files"`
	}](ctx, g, githubMergeWrite, `query($owner: String!, $name: String!, $folder: String!) { repository(owner: $owner, name: $name) { files: `+githubFiles("$folder")+` } }`,
		map[string]any{"folder": base.Target.Oid + ":" + folder}, folder)
	found := gitHead{Branch: base.Name, Commit: base.Target.Oid, Files: serverFolders{held.Files}}
	for _, last := range base.Target.History.Nodes {
		found.Changed = last.Oid
		for _, pull := range last.AssociatedPullRequests.Nodes {
			if pull.MergeCommit.Oid == last.Oid {
				found.Title, found.Merge = pull.Title, &runtime.GitMerge{At: pull.MergedAt, Number: pull.Number, URL: pull.URL, Commit: last.Oid}
			}
		}
	}
	return found, err
}

func (g *githubRepository) open(ctx context.Context, branch string) (*gitProposal, error) {
	open, err := json200(g.api.PullsListWithResponse(ctx, g.owner, g.repo, &githubapi.PullsListParams{State: new(githubapi.PullsListParamsStateOpen), Head: new(g.owner + ":" + branch), PerPage: new(1)}))
	if err != nil || len(open) == 0 {
		return nil, err
	}
	return &gitProposal{Number: open[0].Number, URL: open[0].HTMLURL, Branch: branch, Head: open[0].Head.Sha}, nil
}

// githubCommitMutation is a commit GitHub signs, refused where the branch is
// not at expectedHeadOid, so a push under it is never built on.
const githubCommitMutation = `mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}`

// branch makes a branch at commit, a 422 where one of its name is there.
func (g *githubRepository) branch(ctx context.Context, name, commit string) error {
	_, err := json201(g.api.GitCreateRefWithResponse(ctx, g.owner, g.repo, githubapi.GitCreateRefJSONRequestBody{Ref: "refs/heads/" + name, Sha: commit}))
	return err
}

func (g *githubRepository) propose(ctx context.Context, change gitChange) (gitProposal, error) {
	err := g.branch(ctx, change.Branch, change.On.Commit)
	if httpStatus(err) == http.StatusUnprocessableEntity {
		// Moved there where an earlier change left it, so it holds one change alone.
		_, err = json200(g.api.GitUpdateRefWithResponse(ctx, g.owner, g.repo, "heads/"+change.Branch, githubapi.GitUpdateRefJSONRequestBody{Sha: change.On.Commit, Force: true}))
	}
	if err != nil {
		return gitProposal{}, err
	}
	written, unanswered, err := githubQuery[struct {
		CreateCommitOnBranch struct {
			Commit githubOid `json:"commit"`
		} `json:"createCommitOnBranch"`
	}](ctx, g.r, g.token, githubCommitMutation, map[string]any{"input": map[string]any{
		"branch":          map[string]string{"repositoryNameWithOwner": g.name, "branchName": change.Branch},
		"expectedHeadOid": change.On.Commit,
		"message":         map[string]string{"headline": change.Title, "body": change.Body},
		"fileChanges":     map[string]any{"additions": []map[string]string{{"path": change.Path, "contents": base64.StdEncoding.EncodeToString(change.Content)}}},
	}}, "commit")
	commit := written.CreateCommitOnBranch.Commit.Oid
	if err == nil && (len(unanswered) > 0 || commit == "") {
		err = githubUnread("commit on "+change.Branch, unanswered)
	}
	if err != nil {
		return gitProposal{}, err
	}
	return g.opened(ctx, change, commit)
}

// opened is the pull request of change, whose branch commit heads.
func (g *githubRepository) opened(ctx context.Context, change gitChange, commit string) (gitProposal, error) {
	opened, err := json201(g.api.PullsCreateWithResponse(ctx, g.owner, g.repo, githubapi.PullsCreateJSONRequestBody{Title: change.Title, Head: change.Branch, Base: change.On.Branch, Body: change.Body}))
	made := gitProposal{Number: opened.Number, URL: opened.HTMLURL, Branch: change.Branch, Head: opened.Head.Sha}
	if err != nil {
		// One is open from the branch already, and now holds this commit: an
		// earlier try's, or this one's, whose answer was lost.
		open, unread := g.open(ctx, change.Branch)
		if unread != nil || open == nil {
			return gitProposal{}, err
		}
		made = *open
	}
	made.Commit = commit
	return made, nil
}

func (g *githubRepository) state(ctx context.Context, proposal gitProposal) (gitState, error) {
	now, err := queried[githubMerging](ctx, g, githubPullStatesRead, githubMergeQuery, map[string]any{"number": proposal.Number}, "merge")
	if now.PullRequest.MergeCommit.Oid != "" {
		g.mergedBy(ctx, now.PullRequest.MergedBy)
	}
	checks, _ := now.PullRequest.StatusCheckRollup.checks(proposal.Commit)
	return gitState{Merged: now.PullRequest.MergeCommit.Oid, Onto: now.DefaultBranchRef.Target.Oid, Failing: checksFailing(checks)}, err
}

func (g *githubRepository) squash(ctx context.Context, proposal gitProposal, title, body string) (string, squashing, error) {
	merged, err := json200(g.merges.PullsMergeWithResponse(ctx, g.owner, g.repo, strconv.Itoa(proposal.Number), githubapi.PullsMergeJSONRequestBody{
		MergeMethod: githubapi.PullsMergeJSONBodyMergeMethodSquash, Sha: proposal.Commit, CommitTitle: title, CommitMessage: body,
	}))
	if err == nil && merged.Merged && merged.Sha != "" {
		runtime.MadeAs(ctx, g.as)
		return merged.Sha, squashed, nil
	}
	if err == nil {
		err = &ProviderError{Message: "GitHub did not merge " + g.name + "#" + strconv.Itoa(proposal.Number) + "."}
	}
	if author := runtime.AuthorFrom(ctx); g.as.Login != "" && httpStatus(err) == http.StatusUnauthorized {
		err = &ProviderError{Message: "@" + author.Login + "'s access to GitHub ended, so nothing was merged. Connect it again.", Err: githubGrantOver(ctx, author.Person, g.held)}
		return "", squashRefused, err
	}
	return "", squashAnswer(err), err
}

func (g *githubRepository) drop(ctx context.Context, proposal gitProposal) error {
	if !proposal.Merged {
		if _, err := json200(g.api.PullsUpdateWithResponse(ctx, g.owner, g.repo, strconv.Itoa(proposal.Number), githubapi.PullsUpdateJSONRequestBody{State: githubapi.PullsUpdateJSONBodyStateClosed})); err != nil {
			return err
		}
	}
	_, _ = g.api.GitDeleteRefWithResponse(ctx, g.owner, g.repo, "heads/"+proposal.Branch)
	return nil
}

func (g *githubRepository) texts(ctx context.Context, blobs ...string) (map[string]string, error) {
	found := map[string]string{}
	held, err := g.blobs(ctx, githubContentsRead, blobs...)
	for _, blob := range blobs {
		file := held[blob]
		file.Oid = blob // The one asked for, whatever GitHub says it sent.
		if text, err := file.whole(blob); err == nil {
			found[blob] = text
		}
	}
	return found, err
}

// blobs is each file named, by its id or as COMMIT:PATH, from one query, and
// empty for a path its commit does not hold.
func (g *githubRepository) blobs(ctx context.Context, permissions githubapi.AppPermissions, names ...string) (map[string]gitBlob, error) {
	var declares, asks strings.Builder
	variables, found := map[string]any{}, map[string]gitBlob{}
	for i, name := range names {
		fmt.Fprintf(&declares, ", $b%d: String!", i)
		fmt.Fprintf(&asks, " b%d: object(expression: $b%d) { "+githubBlob+" }", i, i)
		variables[fmt.Sprintf("b%d", i)] = name
	}
	held, err := queried[map[string]gitBlob](ctx, g, permissions, `query($owner: String!, $name: String!`+declares.String()+`) { repository(owner: $owner, name: $name) {`+asks.String()+` } }`, variables, "files")
	for i, name := range names {
		found[name] = held[fmt.Sprintf("b%d", i)]
	}
	return found, err
}

func (g *githubRepository) reading(ctx context.Context) (secret.Value, error) {
	token, err := g.tokenFor(ctx, githubContentsRead)
	return secret.New(token), err
}
