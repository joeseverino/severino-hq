package providers

import (
	"cmp"
	"context"
	"net/http"
	"strings"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// gitHost is one repository on the git host that keeps it, as HQ changes it.
// Each host is one implementation, and what lands a change (landing) knows
// none. A proposal is what the host calls a pull request or a merge request.
type gitHost interface {
	// head is the default branch at its head, with every file of folder and of
	// each folder in it, and what last changed the file at path.
	head(ctx context.Context, folder, path string) (gitHead, error)
	// open is the proposal open from branch, nil where none is.
	open(ctx context.Context, branch string) (*gitProposal, error)
	// propose commits the change on its branch, onto the head it was read at and
	// no later one, and is the proposal open from there. An earlier try may have
	// left the branch, with or without one open, which then holds this alone.
	propose(ctx context.Context, change gitChange) (gitProposal, error)
	// state is how the proposal stands at the commit HQ made. A merge it finds
	// is told as whom its host says made it (runtime.MadeAs), as squash tells its own.
	state(ctx context.Context, proposal gitProposal) (gitState, error)
	// squash merges the proposal as one commit, only while the commit HQ made
	// heads it, saying title and body, or what the host writes where they are
	// "". err is the host's own sentence for every answer but squashed.
	squash(ctx context.Context, proposal gitProposal, title, body string) (commit string, answer squashing, err error)
	// drop closes the proposal, unless Merged, and deletes its branch. Only one
	// it could not close is an error.
	drop(ctx context.Context, proposal gitProposal) error
	// texts is each file's text by the git blob it is, without those no commit
	// ever held and those that are no whole text.
	texts(ctx context.Context, blobs ...string) (map[string]string, error)
	// reading is a token that reads the repository and no more, for a server to
	// fetch with.
	reading(ctx context.Context) (secret.Value, error)
}

// notPlanned is the name of a repository HQ's update plan does not name.
type notPlanned string

func (n notPlanned) Error() string { return "HQ's update plan does not name " + string(n) + "." }

// gitHostOf is the repository on its host, to be read and written: the one way
// there, and only to one that a Forgejo connection or HQ's update plan names.
func (r *Registry) gitHostOf(ctx context.Context, repository string) (gitHost, error) {
	planned := (&githubRepository{r: r, name: repository}).optedIn()
	var kept *forgejoRepository
	var unusable error
	for _, ref := range r.Supplied.Refs(runtime.ConnectionProviderForgejo) {
		f, err := r.forgejo(ref)
		switch {
		case err != nil:
			unusable = err
			continue
		case !strings.EqualFold(f.kept.Repository, repository):
			continue
		case planned || kept != nil:
			return nil, refusedChange("HQ is connected to more than one repository named %s, so it changes none.", repository)
		case !f.manages:
			return nil, refusedChange("HQ only reads %s through the connection %s. Connect it again with manages=yes.", repository, ref)
		}
		kept = f.writing()
	}
	if kept != nil {
		return kept, nil
	}
	if !planned {
		return nil, cmp.Or(unusable, error(notPlanned(repository)))
	}
	g, err := r.githubInstalledOn(ctx, repository)
	if err == nil {
		err = g.writesAs(ctx, githubMergeWrite)
	}
	return g, err
}

// gitHead is a default branch at its head.
type gitHead struct {
	Branch, Commit string
	Files          serverFolders
	// Changed is the last commit to the file asked about, "" for none, and Merge
	// the proposal merged as that commit, by its Title, nil for none.
	Changed, Title string
	Merge          *runtime.GitMerge
}

// gitChange is one file changed by one commit onto On, from a branch of its own.
type gitChange struct {
	On                        gitHead
	Branch, Path, Title, Body string
	Content                   []byte
}

// gitProposal is a pull request, or a merge request, of HQ's own.
type gitProposal struct {
	Number      int
	URL, Branch string
	// Head is the commit that heads it as the host says, and Commit the one HQ
	// made, "" where nothing says which that is.
	Head, Commit string
	Merged       bool
}

// gitState is how a proposal stands: the commit it was merged as, "" while it
// is not, the default branch's head now, and each failed check by its name.
type gitState struct {
	Merged, Onto string
	Failing      []string
}

// squashing is how a host answered a merge.
type squashing int

const (
	squashRefused    squashing = iota // for good
	squashed                          // merged by this
	squashMoved                       // another commit heads the proposal
	squashNotYet                      // may pass, as while a check is under way
	squashUnanswered                  // may be merged
)

// squashAnswer is what a merge that failed says. A failure of the host's own,
// 500 or over, may have merged it, as no answer may.
func squashAnswer(err error) squashing {
	return map[int]squashing{
		0: squashUnanswered, http.StatusInternalServerError: squashUnanswered, http.StatusConflict: squashMoved, http.StatusMethodNotAllowed: squashNotYet,
	}[min(httpStatus(err), http.StatusInternalServerError)]
}

// serverFolders is a folder's files and those of each server's folder in it:
// a file has text, a folder entries.
type serverFolders struct {
	Object gitEntries[gitFolder]
}

type gitFolder struct {
	gitBlob
	gitEntries[gitBlob]
}

// gitBlob is a text file, whose text is left out where it is not one. The
// host paired Text with Oid, so Text is read through whole alone.
type gitBlob struct {
	Oid         string  `json:"oid"`
	Text        *string `json:"text"`
	IsTruncated bool    `json:"isTruncated"`
}

// whole is the text, only where it is what Oid names: a person approves the text
// and a server loads the file by its id.
func (b gitBlob) whole(name string) (string, error) {
	if b.Text == nil || b.IsTruncated {
		return "", &ProviderError{Message: name + " is not a whole text file"}
	}
	if edge.Blob([]byte(*b.Text)) != b.Oid {
		return "", &ProviderError{Message: "the git host sent another text for " + name + " than the one it names"}
	}
	return *b.Text, nil
}

type gitEntries[T any] struct {
	Entries []gitEntry[T] `json:"entries"`
}

type gitEntry[T any] struct {
	Name   string `json:"name"`
	Object T      `json:"object"`
}

// serverFolder is one server's files, by their names.
type serverFolder map[string]gitBlob

// files is the folder's own.
func (f serverFolders) files() serverFolder {
	files := serverFolder{}
	for _, each := range f.Object.Entries {
		files[each.Name] = each.Object.gitBlob
	}
	return files
}

func (f serverFolders) folder(server string) serverFolder {
	files := serverFolder{}
	for _, each := range f.Object.Entries {
		if each.Name == server {
			for _, file := range each.Object.Entries {
				files[file.Name] = file.Object
			}
		}
	}
	return files
}
