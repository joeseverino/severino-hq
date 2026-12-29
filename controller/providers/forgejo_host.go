package providers

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"fmt"
	"net/http"
	"net/url"
	pathlib "path"
	"slices"
	"strings"
	"unicode/utf8"

	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Forgejo as the host of a repository HQ changes (gitHost).

type forgejoBranch struct {
	Name   string `json:"name"`
	Commit struct {
		ID string `json:"id"`
	} `json:"commit"`
	Protected    bool `json:"protected"`
	UserCanPush  bool `json:"user_can_push"`
	UserCanMerge bool `json:"user_can_merge"`
}

type forgejoPull struct {
	Number   int            `json:"number"`
	URL      string         `json:"html_url"`
	Title    string         `json:"title"`
	MergedAt string         `json:"merged_at"`
	Merged   string         `json:"merge_commit_sha"`
	Head     forgejoPullEnd `json:"head"`
	Base     forgejoPullEnd `json:"base"`
}

// forgejoPullEnd is a branch a pull request joins, at its head now.
type forgejoPullEnd struct {
	Name       string `json:"label"`
	Sha        string `json:"sha"`
	Repository int    `json:"repo_id"`
}

func (f *forgejoRepository) defaultBranch(ctx context.Context) (forgejoBranch, error) {
	repository, err := forgejoAsked[struct {
		DefaultBranch string `json:"default_branch"`
	}](ctx, f, "GET", "", nil)
	if httpStatus(err) == http.StatusNotFound {
		err = &ProviderError{Message: "Forgejo shows HQ no repository " + f.kept.Repository, Failure: runtime.FailureClassPermission}
	}
	if err != nil {
		return forgejoBranch{}, err
	}
	branch, err := forgejoAsked[forgejoBranch](ctx, f, "GET", "/branches/"+escaped(repository.DefaultBranch), nil)
	if err == nil && (branch.Name == "" || branch.Commit.ID == "") {
		err = &ProviderError{Message: "Forgejo named no default branch of " + f.kept.Repository}
	}
	return branch, err
}

// escaped is a branch or a file as an address has it.
func escaped(name string) string { return (&url.URL{Path: name}).EscapedPath() }

func (f *forgejoRepository) head(ctx context.Context, folder, path string) (gitHead, error) {
	branch, err := f.defaultBranch(ctx)
	if err != nil {
		return gitHead{}, err
	}
	found := gitHead{Branch: branch.Name, Commit: branch.Commit.ID}
	if found.Files, err = f.files(ctx, found.Commit, folder); err != nil || path == "" {
		return found, err
	}
	file, err := forgejoAsked[struct {
		Changed string `json:"last_commit_sha"`
	}](ctx, f, "GET", "/contents/"+escaped(path)+"?ref="+found.Commit, nil)
	if err == nil {
		found.Changed = file.Changed
		var pull forgejoPull
		if pull, err = forgejoAsked[forgejoPull](ctx, f, "GET", "/commits/"+file.Changed+"/pull", nil); err == nil {
			found.Title, found.Merge = pull.Title, &runtime.GitMerge{At: pull.MergedAt, Number: pull.Number, URL: pull.URL, Commit: file.Changed}
		}
	}
	if httpStatus(err) == http.StatusNotFound {
		err = nil // No such file, or no pull request that made the commit.
	}
	return found, err
}

// files is every file of folder and of each folder in it, at commit.
func (f *forgejoRepository) files(ctx context.Context, commit, folder string) (serverFolders, error) {
	type entry struct{ Name, Type, Sha string }
	list := func(folder string) ([]entry, error) {
		held, err := forgejoAsked[[]entry](ctx, f, "GET", "/contents/"+escaped(folder)+"?ref="+commit, nil)
		if httpStatus(err) == http.StatusNotFound {
			return nil, nil // The commit holds no such folder.
		}
		if err == nil && slices.ContainsFunc(held, func(each entry) bool { return each.Name == "" || each.Sha == "" }) {
			err = &ProviderError{Message: "Forgejo named no file or no content of one in " + folder}
		}
		return held, err
	}
	known := map[string]gitBlob{}
	file := func(blob string) (gitBlob, error) {
		if held, read := known[blob]; read {
			return held, nil
		}
		found, err := f.blob(ctx, blob)
		known[blob] = found
		return found, err
	}
	var found serverFolders
	servers, err := list(folder)
	if err != nil {
		return found, err
	}
	for _, server := range servers {
		held := gitEntry[gitFolder]{Name: server.Name}
		var files []entry
		switch server.Type {
		case "file":
			held.Object.gitBlob, err = file(server.Sha)
		case "dir":
			files, err = list(folder + "/" + server.Name)
		}
		for _, each := range files {
			if each.Type == "file" && err == nil {
				var blob gitBlob
				blob, err = file(each.Sha)
				held.Object.Entries = append(held.Object.Entries, gitEntry[gitBlob]{Name: each.Name, Object: blob})
			}
		}
		if err != nil {
			return found, err
		}
		found.Object.Entries = append(found.Object.Entries, held)
	}
	return found, nil
}

// forgejoAll is every page of a list, whose address ends where its page is asked
// for. A server may hold its pages under the limit asked, so only an empty one
// is the last.
func forgejoAll[T any](ctx context.Context, f *forgejoRepository, list string) ([]T, error) {
	return paged("Forgejo", 1, func(page int) ([]T, error) {
		return forgejoAsked[[]T](ctx, f, "GET", fmt.Sprintf("%slimit=50&page=%d", list, page), nil)
	})
}

func (p forgejoPull) proposal() *gitProposal {
	return &gitProposal{Number: p.Number, URL: p.URL, Branch: p.Head.Name, Head: p.Head.Sha}
}

func (f *forgejoRepository) open(ctx context.Context, branch string) (*gitProposal, error) {
	pulls, err := forgejoAll[forgejoPull](ctx, f, "/pulls?state=open&")
	for _, each := range pulls {
		// A fork's branch may have the same name.
		if each.Head.Name == branch && each.Head.Repository == each.Base.Repository {
			return each.proposal(), err
		}
	}
	return nil, err
}

// propose is made from a branch of its own each time. Forgejo moves none, and
// closes the pull requests of a deleted one by its name a while later, so a
// name used again could close the new one. What an earlier try left is
// dropped first.
func (f *forgejoRepository) propose(ctx context.Context, change gitChange) (gitProposal, error) {
	branches, err := forgejoAll[forgejoBranch](ctx, f, "/branches?")
	if err != nil {
		return gitProposal{}, err
	}
	for _, each := range branches {
		if !strings.HasPrefix(each.Name, change.Branch+"-") {
			continue
		}
		left, err := f.open(ctx, each.Name)
		if err == nil && left == nil {
			left = &gitProposal{Branch: each.Name, Merged: true} // Nothing is open to close.
		}
		if err == nil {
			err = f.drop(ctx, *left)
		}
		if err != nil {
			return gitProposal{}, err
		}
	}
	branch := change.Branch + "-" + strings.ToLower(rand.Text()[:8])
	if _, err := forgejoAsked[struct{}](ctx, f, "POST", "/branches", map[string]string{"new_branch_name": branch, "old_ref_name": change.On.Commit}); err != nil {
		return gitProposal{}, err
	}
	server, name := pathlib.Split(change.Path)
	written, err := forgejoAsked[struct {
		Commit struct {
			Sha     string                 `json:"sha"`
			Parents []struct{ Sha string } `json:"parents"`
		} `json:"commit"`
	}](ctx, f, "PUT", "/contents/"+escaped(change.Path), map[string]string{
		"branch": branch, "message": change.Title + "\n\n" + change.Body, "content": base64.StdEncoding.EncodeToString(change.Content),
		"sha": change.On.Files.folder(pathlib.Base(server))[name].Oid,
	})
	if err != nil {
		return gitProposal{}, err
	}
	// Forgejo guards the file and not the branch, which others may write to.
	if parents := written.Commit.Parents; len(parents) != 1 || parents[0].Sha != change.On.Commit {
		return gitProposal{}, refusedChange("Someone else changed %s, so HQ stopped.", branch)
	}
	pull, err := forgejoAsked[forgejoPull](ctx, f, "POST", "/pulls", map[string]string{"head": branch, "base": change.On.Branch, "title": change.Title, "body": change.Body})
	made := pull.proposal()
	if err != nil {
		// It may be open all the same, where the answer was lost.
		open, unread := f.open(ctx, branch)
		if unread != nil || open == nil {
			return gitProposal{}, err
		}
		made = open
	}
	made.Commit = written.Commit.Sha
	return *made, nil
}

func (f *forgejoRepository) pull(ctx context.Context, number int) (forgejoPull, error) {
	return forgejoAsked[forgejoPull](ctx, f, "GET", fmt.Sprintf("/pulls/%d", number), nil)
}

func (f *forgejoRepository) state(ctx context.Context, proposal gitProposal) (gitState, error) {
	pull, err := f.pull(ctx, proposal.Number)
	now := gitState{Merged: pull.Merged, Onto: pull.Base.Sha}
	if err != nil {
		return now, err
	}
	checks, err := forgejoAsked[struct {
		Statuses []struct{ Context, Status string } `json:"statuses"`
	}](ctx, f, "GET", "/commits/"+proposal.Commit+"/status", nil)
	for _, each := range checks.Statuses {
		if each.Status == "failure" || each.Status == "error" {
			now.Failing = append(now.Failing, each.Context)
		}
	}
	return now, err
}

func (f *forgejoRepository) squash(ctx context.Context, proposal gitProposal, title, body string) (string, squashing, error) {
	_, err := forgejoAsked[struct{}](ctx, f, "POST", fmt.Sprintf("/pulls/%d/merge", proposal.Number), map[string]string{
		"Do": "squash", "head_commit_id": proposal.Commit, "MergeTitleField": title, "MergeMessageField": body,
	})
	if err != nil {
		return "", squashAnswer(err), err
	}
	// It answers a merge with nothing.
	pull, err := f.pull(ctx, proposal.Number)
	if err == nil && pull.Merged != "" {
		return pull.Merged, squashed, nil
	}
	if err == nil {
		err = &ProviderError{Message: fmt.Sprintf("Forgejo did not say what #%d was merged as", proposal.Number)}
	}
	return "", squashUnanswered, err
}

func (f *forgejoRepository) drop(ctx context.Context, proposal gitProposal) error {
	if !proposal.Merged {
		if _, err := forgejoAsked[struct{}](ctx, f, "PATCH", fmt.Sprintf("/pulls/%d", proposal.Number), map[string]string{"state": "closed"}); err != nil {
			return err
		}
	}
	_, _ = forgejoAsked[struct{}](ctx, f, "DELETE", "/branches/"+escaped(proposal.Branch), nil)
	return nil
}

// blob is the file by that name, without a text where the repository has none
// or it is none.
func (f *forgejoRepository) blob(ctx context.Context, blob string) (gitBlob, error) {
	held, err := forgejoAsked[struct {
		Content []byte `json:"content"`
		Size    int    `json:"size"`
	}](ctx, f, "GET", "/git/blobs/"+escaped(blob), nil)
	found := gitBlob{Oid: blob}
	switch httpStatus(err) {
	case http.StatusBadRequest, http.StatusNotFound:
		return found, nil
	}
	// One too large comes without its content.
	if err == nil && len(held.Content) == held.Size && utf8.Valid(held.Content) && !bytes.ContainsRune(held.Content, 0) {
		found.Text = new(string(held.Content))
	}
	return found, err
}

func (f *forgejoRepository) texts(ctx context.Context, blobs ...string) (map[string]string, error) {
	found := map[string]string{}
	for _, blob := range blobs {
		file, err := f.blob(ctx, blob)
		if err != nil {
			return found, err
		}
		if text, err := file.whole(blob); err == nil {
			found[blob] = text
		}
	}
	return found, nil
}

func (f *forgejoRepository) reading(context.Context) (secret.Value, error) {
	return f.kept.ReadToken, nil
}
