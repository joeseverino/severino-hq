package providers

import (
	"context"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// One file of a repository's default branch changed by HQ itself: read at its
// head, edited, committed on a branch of its own and merged once the checks
// its rules require pass. What a change may touch is its own to say
// (caddy_publish.go, firewall_change.go); how it lands is here alone.

// mergeWait is how long a pull request of its own is given to pass the checks
// its branch's rules require, which judge the files it changes.
const mergeWait = 60 * time.Second

// closeWait is how long closing one takes at most, once whatever asked has ended.
const closeWait = 15 * time.Second

// headQuery asks for tree at the default branch's head, the commit that last
// changed the file at $path, and the last pull request merged from
// a change's branch, so a change asked for again finds what it did.
func headQuery(tree string) string {
	return `query($owner: String!, $name: String!, $path: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name target { ... on Commit {
      oid
      history(first: 1, path: $path) { nodes { oid } }
      ` + tree + `
    } } }
    pullRequests(headRefName: $branch, states: [MERGED], first: 1, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { number url mergedAt mergeCommit { oid } }
    }
  }
}`
}

// serverFiles is every file of a folder and of each server's folder in it.
const serverFiles = `{ object { ... on Tree { entries { name object { ` + wholeText + ` ... on Tree { entries { name object { ` + wholeText + ` } } } } } } } }`

const wholeText = `... on Blob { oid text isTruncated }`

// serverFolders is what serverFiles answers: a file has text, a folder entries.
type serverFolders struct {
	Object githubEntries[struct {
		githubBlob
		githubEntries[githubBlob]
	}] `json:"object"`
}

// githubBlob is a text file, whose text GitHub leaves out where it is not one.
type githubBlob struct {
	Oid         string  `json:"oid"`
	Text        *string `json:"text"`
	IsTruncated bool    `json:"isTruncated"`
}

func (b githubBlob) whole(name string) (string, error) {
	if b.Text == nil || b.IsTruncated {
		return "", &ProviderError{Message: name + " is not a file GitHub sent whole"}
	}
	return *b.Text, nil
}

type githubEntries[T any] struct {
	Entries []struct {
		Name   string `json:"name"`
		Object T      `json:"object"`
	} `json:"entries"`
}

// gitHead is what headQuery answers.
type gitHead struct {
	DefaultBranchRef struct {
		Name   string `json:"name"`
		Target struct {
			Oid     string        `json:"oid"`
			History githubHistory `json:"history"`
			File    serverFolders `json:"file"`
		} `json:"target"`
	} `json:"defaultBranchRef"`
	PullRequests struct {
		Nodes []struct {
			Number      int    `json:"number"`
			URL         string `json:"url"`
			MergedAt    string `json:"mergedAt"`
			MergeCommit struct {
				Oid string `json:"oid"`
			} `json:"mergeCommit"`
		} `json:"nodes"`
	} `json:"pullRequests"`
}

// serverFolder is one server's files, by their names.
type serverFolder map[string]githubBlob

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

// madeLast is the merge of the change's own that is the last commit to
// the file, nil where another is.
func (h gitHead) madeLast() *runtime.GitMerge {
	changed, pulls := h.DefaultBranchRef.Target.History.Nodes, h.PullRequests.Nodes
	if len(changed) == 0 || len(pulls) == 0 || pulls[0].MergeCommit.Oid != changed[0].Oid {
		return nil
	}
	return &runtime.GitMerge{At: pulls[0].MergedAt, Number: pulls[0].Number, URL: pulls[0].URL, Commit: pulls[0].MergeCommit.Oid}
}

func refusedChange(format string, args ...any) error {
	return &ProviderError{Message: fmt.Sprintf(format, args...)}
}

// landing is one change of one file, on its way. It is written by position,
// so none is made that leaves out what it says.
type landing struct {
	g *githubRepository
	// tree is what of the repository the change is judged by, and path the file it changes.
	tree, path string
	// branch is the one it is merged from, its own, and body what HQ says of it,
	// in its pull request and in the commit it is merged as alike.
	branch, title, body string
	// edited is the file as the change leaves it, nil where that is how the
	// default branch holds it, or why what it holds is not the change's to touch.
	edited func(serverFolders) (*string, error)
}

// land has the default branch hold the file as edited leaves it, through a
// pull request of one commit merged once its checks pass, and is the commit
// that then holds it. Where the branch holds it so already it writes nothing,
// and answers the commit, and the merge that put it there when that is this
// change's own. A branch that moved under it is read again, once.
func (l landing) land(ctx context.Context) (merged *runtime.GitMerge, at string, err error) {
	g, branch := l.g, l.branch
	if l.body == "" {
		return nil, "", refusedChange("HQ said nothing of this change, so nothing was written.")
	}
	for again := false; ; again = true {
		held, err := g.headOf(ctx, l.tree, l.path, branch)
		if err != nil {
			return nil, "", err
		}
		text, err := l.edited(held.DefaultBranchRef.Target.File)
		if err != nil {
			return nil, "", err
		}
		base := held.DefaultBranchRef
		if text == nil {
			return held.madeLast(), base.Target.Oid, nil
		}
		if err := g.branched(ctx, branch, base.Target.Oid); err != nil {
			return nil, "", err
		}
		commit, err := g.committed(ctx, branch, base.Target.Oid, l.path, []byte(*text), l.title, l.body)
		if err != nil {
			return nil, "", err
		}
		pull, err := json201(g.create(ctx, branch, base.Name, l.title, l.body))
		number, address := pull.Number, pull.HTMLURL
		if err != nil {
			// One is open from the branch already, and now holds this commit: an
			// earlier try's, or this one's, whose answer was lost.
			open, unread := g.openFrom(ctx, branch)
			if unread != nil || len(open) == 0 {
				return nil, "", err
			}
			number, address = open[0].Number, open[0].HTMLURL
		}
		made, moved, err := l.merged(ctx, number, commit, base.Target.Oid)
		if moved && !again {
			continue
		}
		if err != nil {
			return nil, "", g.closed(ctx, number, branch, err)
		}
		// The next change from it starts it again, so one left behind costs nothing.
		_, _ = g.api.GitDeleteRefWithResponse(ctx, g.owner, g.repo, "heads/"+branch)
		return &runtime.GitMerge{At: stamp(g.r.Now()), Number: number, URL: address, Commit: made}, made, nil
	}
}

// merged merges the pull request at head, asked again while GitHub answers that
// it cannot be merged yet (405), and while neither it nor a read of it is
// answered, for as long as a check of it takes. GitHub's
// own answer for the pull request says what became of it, a merge whose answer
// was lost included, and a check that failed ends it by its name. moved is a
// head that is not the pull request's (409), or a base that has moved.
func (l landing) merged(ctx context.Context, number int, head, base string) (made string, moved bool, err error) {
	g := l.g
	for ends := time.Now().Add(mergeWait); ; {
		// Titled as GitHub titles one, and said whole, so it lists no co-author.
		made, err = g.squashed(ctx, githubapi.PullsMergeJSONRequestBody{Sha: head, CommitTitle: fmt.Sprintf("%s (#%d)", l.title, number), CommitMessage: l.body}, number)
		status := httpStatus(err)
		if err == nil || status == http.StatusConflict {
			return made, err != nil, err
		}
		lost := status == 0 || status >= http.StatusInternalServerError
		if status != http.StatusMethodNotAllowed && !lost {
			return "", false, err
		}
		now, unread := queried[githubMerging](ctx, g, githubPullStatesRead, githubMergeQuery, map[string]any{"number": number}, "merge")
		if unread == nil {
			pull := now.PullRequest
			if pull.Merged {
				return pull.MergeCommit.Oid, false, nil
			}
			if now.DefaultBranchRef.Target.Oid != base {
				return "", true, refusedChange("The branch #%d goes into moved twice: %v", number, err)
			}
			checks, _ := pull.StatusCheckRollup.checks(head)
			if failing := checksFailing(checks); len(failing) > 0 {
				return "", false, refusedChange("#%d fails its check: %s.", number, strings.Join(failing, ", "))
			}
		}
		over := !time.Now().Before(ends)
		if lost && (unread == nil || over) {
			return "", false, err
		}
		if over {
			return "", false, refusedChange("GitHub did not merge #%d in %s: %v", number, mergeWait, err)
		}
		if err := clock.Sleep(ctx, 2*time.Second); err != nil {
			return "", false, err
		}
	}
}

// closed is refusal, with the pull request it gives up on closed, so nothing
// merges it later, though what asked for it has run out of time.
func (g *githubRepository) closed(ctx context.Context, number int, branch string, refusal error) error {
	if httpStatus(refusal) == http.StatusUnauthorized {
		return refusal // HQ's credential closes nothing either.
	}
	ctx, stop := context.WithTimeout(context.WithoutCancel(ctx), closeWait)
	defer stop()
	if _, err := json200(g.api.PullsUpdateWithResponse(ctx, g.owner, g.repo, strconv.Itoa(number), githubapi.PullsUpdateJSONRequestBody{State: githubapi.PullsUpdateJSONBodyStateClosed})); err != nil {
		return fmt.Errorf("HQ could not close #%d, so look at it on GitHub: %w", number, refusal)
	}
	_, _ = g.api.GitDeleteRefWithResponse(ctx, g.owner, g.repo, "heads/"+branch)
	return refusal
}

// headOf is the default branch at its head, with tree of it (headQuery).
func (g *githubRepository) headOf(ctx context.Context, tree, path, branch string) (gitHead, error) {
	now, err := queried[gitHead](ctx, g, githubMergeWrite, headQuery(tree), map[string]any{"path": path, "branch": branch}, "default branch")
	if err == nil && (now.DefaultBranchRef.Name == "" || now.DefaultBranchRef.Target.Oid == "") {
		err = &ProviderError{Message: "GitHub named no default branch of " + g.name}
	}
	return now, err
}
