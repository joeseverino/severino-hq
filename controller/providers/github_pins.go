package providers

import (
	"context"
	"regexp"
	"strings"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Every uses: line a repository's workflows and composite actions run, and
// the commit each unpinned one names now.

var (
	// A uses: value: an action or reusable workflow and the ref it is taken at.
	githubUses   = regexp.MustCompile(`(?m)^\s*(?:-\s*)?uses:\s*["']?([^\s"'#]+)`)
	githubCommit = regexp.MustCompile(`^[0-9a-f]{40}$`)
	// A reusable workflow another repository holds.
	githubCalled = regexp.MustCompile(`^[^./][^/]*/[^/]+/\.github/workflows/[^/]+\.ya?ml$`)
	// A file whose uses: lines run: a workflow, or a local composite action's own.
	githubUsesFile = regexp.MustCompile(`^\.github/(workflows/[^/]+|actions/[^/]+/action)\.ya?ml$`)
)

// githubPinsQuery is every workflow file, and each local composite action's
// action.yml, with its text, in one GraphQL query, which spends GraphQL's
// points rather than the installation's REST requests. A directory the
// branch does not hold answers null: nothing in it to pin.
const githubPinsQuery = `query($owner: String!, $name: String!, $workflows: String!, $actions: String!) {
  repository(owner: $owner, name: $name) {
    workflows: object(expression: $workflows) { ...files }
    actions: object(expression: $actions) { ... on Tree { entries { object { ...files } } } }
  }
}
fragment files on Tree { entries { path object { ` + githubBlob + ` } } }`

// githubTree is a directory as the query answers it: each entry's path, and
// its text where it is a file.
type githubTree struct {
	Entries []struct {
		Path   string  `json:"path"`
		Object gitBlob `json:"object"`
	} `json:"entries"`
}

type githubUsesFound struct {
	pins   []runtime.WorkflowPin
	called []string
	forms  []runtime.WorkflowForm
}

// usesFiles is every workflow file's path and text, then every local
// composite action's.
func (g *githubRepository) usesFiles(ctx context.Context, branch string) ([][2]string, error) {
	answer, err := queried[struct {
		Workflows githubTree `json:"workflows"`
		Actions   struct {
			Entries []struct {
				Object githubTree `json:"object"`
			} `json:"entries"`
		} `json:"actions"`
	}](ctx, g, githubRead, githubPinsQuery, map[string]any{"workflows": branch + ":.github/workflows", "actions": branch + ":.github/actions"}, "workflow files")
	if err != nil {
		return nil, err
	}
	trees := []githubTree{answer.Workflows}
	for _, action := range answer.Actions.Entries {
		trees = append(trees, action.Object)
	}
	files := [][2]string{}
	for _, tree := range trees {
		for _, entry := range tree.Entries {
			if entry.Object.Text == nil || !githubUsesFile.MatchString(entry.Path) {
				continue
			}
			text, err := entry.Object.whole(entry.Path)
			if err != nil {
				return nil, err
			}
			files = append(files, [2]string{entry.Path, text})
		}
	}
	return files, nil
}

// workflowUses is every uses: line not pinned to a commit, with the commit
// its ref names now, and every workflow called from another repository, pinned
// or not: what a called workflow uses lives in that repository, not this one.
func (g *githubRepository) workflowUses(ctx context.Context, branch string) (githubUsesFound, error) {
	files, err := g.usesFiles(ctx, branch)
	if err != nil {
		return githubUsesFound{}, err
	}
	found := githubUsesFound{pins: []runtime.WorkflowPin{}, called: []string{}, forms: workflowForms(files)}
	resolved := map[string]string{}
	called := map[string]bool{}
	for _, file := range files {
		path := file[0]
		for _, match := range githubUses.FindAllStringSubmatch(file[1], -1) {
			uses := match[1]
			action, at, versioned := strings.CutLast(uses, "@")
			if strings.HasPrefix(uses, "./") || strings.HasPrefix(uses, "docker://") || !versioned {
				continue
			}
			if githubCalled.MatchString(action) {
				called[uses] = true
			}
			if githubCommit.MatchString(at) {
				continue
			}
			parts := strings.Split(action, "/")
			source := strings.Join(parts[:min(len(parts), 2)], "/")
			key := source + "@" + at
			sha, seen := resolved[key]
			if !seen {
				sha = g.commitOf(ctx, source, at)
				resolved[key] = sha
			}
			found.pins = append(found.pins, runtime.WorkflowPin{Path: path, Uses: uses, Action: action, Ref: at, Sha: sha})
		}
	}
	found.called = sortedKeys(called)
	return found, nil
}

// commitOf is the commit a tag or branch of source names now, or "" when it
// could not be read. Resolved once per action and ref in a sweep, under the
// read-only token of the repository being read; only a commit that was read
// is shared, since one repository's token failing says nothing of the next's.
func (g *githubRepository) commitOf(ctx context.Context, source, at string) string {
	sha, _ := cached(ctx, "github.commit|"+source+"|"+at, func() (string, error) {
		owner, repo, err := githubRepositoryName(source)
		if err != nil {
			return "", err
		}
		commit, err := json200(g.api.ReposGetCommitWithResponse(ctx, owner, repo, at))
		if err == nil && !githubCommit.MatchString(commit.Sha) {
			err = &ProviderError{Message: "the ref names no commit"}
		}
		if err != nil {
			return "", err
		}
		return commit.Sha, nil
	})
	return sha
}
