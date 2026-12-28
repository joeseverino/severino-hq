package providers

import (
	"context"
	"fmt"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// One file of a repository's default branch changed by HQ itself: read at its
// head, edited, committed on a branch of its own and merged once the checks
// its rules require pass. What a change may touch is its own to say
// (caddy_publish.go, firewall_change.go); how it lands is here alone.

// mergeWait is how long a proposal of its own is given to pass the checks
// its branch's rules require, which judge the files it changes.
const mergeWait = 60 * time.Second

// closeWait is how long closing one takes at most, once whatever asked has ended.
const closeWait = 15 * time.Second

func refusedChange(format string, args ...any) error {
	return &ProviderError{Message: fmt.Sprintf(format, args...)}
}

// landing is one change of one file, on its way. It is written by position,
// so none is made that leaves out what it says.
type landing struct {
	r   *Registry
	git gitHost
	// folder is what of the repository the change is judged by, and path the file it changes.
	folder, path string
	// under begins the branch it is merged from, which ends in the operation's
	// id: every try of one operation has the same one, and no other change has it.
	under string
	// title is the same each time the change is asked for, so its merge is found
	// by it, and body what HQ says of it, in its proposal and in the commit it is
	// merged as alike.
	title, body string
	// edited is the file as the change leaves it, nil where that is how the
	// default branch holds it, or why what it holds is not the change's to touch.
	edited func(serverFolders) (*string, error)
}

// land has the default branch hold the file as edited leaves it, through a
// proposal of one commit merged once its checks pass, and is the commit
// that then holds it. Where the branch holds it so already it writes nothing,
// and answers the commit, and the merge that put it there when that is this
// change's own, whichever operation asked for it. A branch that moved under it
// is read again, once.
func (l landing) land(ctx context.Context) (merged *runtime.GitMerge, at string, err error) {
	if l.body == "" {
		return nil, "", refusedChange("HQ said nothing of this change, so nothing was written.")
	}
	for again := false; ; again = true {
		held, err := l.git.head(ctx, l.folder, l.path)
		if err != nil {
			return nil, "", err
		}
		text, err := l.edited(held.Files)
		if err != nil {
			return nil, "", err
		}
		if text == nil {
			if held.Title != l.title {
				held.Merge = nil
			}
			return held.Merge, held.Commit, nil
		}
		proposal, err := l.git.propose(ctx, gitChange{On: held, Branch: l.under + runtime.OperationFrom(ctx), Path: l.path, Title: l.title, Body: l.body, Content: []byte(*text)})
		if err != nil {
			return nil, "", err
		}
		made, moved, err := l.merged(ctx, proposal, held.Commit)
		if moved && !again {
			continue
		}
		if err != nil {
			return nil, "", l.closed(ctx, proposal, err)
		}
		proposal.Merged = true
		_ = l.git.drop(ctx, proposal)
		return &runtime.GitMerge{At: stamp(l.r.Now()), Number: proposal.Number, URL: proposal.URL, Commit: made}, made, nil
	}
}

// merged merges the proposal, asked again while its host answers that it cannot
// be merged yet, for as long as a check of it takes, and never before a read of
// it says it is not merged. That read says what became of it, a merge whose
// answer was lost included, and a check that failed ends it by its name. moved is another commit heading the proposal, or a
// default branch no longer at base.
func (l landing) merged(ctx context.Context, proposal gitProposal, base string) (made string, moved bool, err error) {
	number := proposal.Number
	for ends := time.Now().Add(mergeWait); ; {
		// Titled as a host titles one, and said whole, so it lists no co-author.
		made, answer, err := l.git.squash(ctx, proposal, fmt.Sprintf("%s (#%d)", l.title, number), l.body)
		if answer != squashNotYet && answer != squashUnanswered {
			return made, answer == squashMoved, err
		}
		now, unread := l.git.state(ctx, proposal)
		for unread != nil && time.Now().Before(ends) {
			if err := clock.Sleep(ctx, time.Second); err != nil {
				return "", false, err
			}
			now, unread = l.git.state(ctx, proposal)
		}
		if unread == nil {
			if now.Merged != "" {
				return now.Merged, false, nil
			}
			if now.Onto != base {
				return "", true, refusedChange("The branch #%d goes into moved twice: %v", number, err)
			}
			if len(now.Failing) > 0 {
				return "", false, refusedChange("#%d fails its check: %s.", number, strings.Join(now.Failing, ", "))
			}
		}
		if answer == squashUnanswered {
			return "", false, err
		}
		if !time.Now().Before(ends) {
			return "", false, refusedChange("#%d was not merged in %s: %v", number, mergeWait, err)
		}
		if err := clock.Sleep(ctx, time.Second); err != nil {
			return "", false, err
		}
	}
}

// closed is refusal, with the proposal it gives up on closed, so nothing
// merges it later, though what asked for it has run out of time.
func (l landing) closed(ctx context.Context, proposal gitProposal, refusal error) error {
	if class, _ := runtime.Classify(refusal); class == runtime.FailureClassCredential {
		return refusal // HQ's credential closes nothing either.
	}
	ctx, stop := context.WithTimeout(context.WithoutCancel(ctx), closeWait)
	defer stop()
	if l.git.drop(ctx, proposal) != nil {
		return fmt.Errorf("HQ could not close #%d, so close it there: %w", proposal.Number, refusal)
	}
	return refusal
}
