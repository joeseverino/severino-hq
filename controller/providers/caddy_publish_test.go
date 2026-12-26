package providers

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"testing"
	"testing/synctest"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

const (
	albumLine = "import app photos.example.com 2342\n"
	notesLine = "import app notes.example.com 8080\n"
	wikiLine  = "import app wiki.example.com 8090\n"
	// signedInLine is albumLine once somebody asked for sign-in there.
	signedInLine = "import signed_in photos.example.com 2342\n"
	// caddyfileBlob is what a server says an approval must name.
	caddyfileBlob = "3b18e512dba79e4c8300dd08aeb37f8e728b8dad"
)

// repository is a repository of two servers' sites and the server edge, which
// applies what its default branch holds: what each request does stays done,
// whether or not its answer arrives.
type repository struct {
	*estate
	commits  map[string]map[string]string
	parents  map[string]string
	changed  map[string]string
	main     string
	branches map[string]string
	pulls    []*pull
	serving  string
	// refuses is why the server refuses a file, "" where it takes it.
	refuses func(sites string) (outcome, reason string)
	// lost is which write's answer is lost, counted down to it.
	lost int
	// merging runs once, as the first merge is asked for.
	merging func()
	// expected is how many merges are refused before GitHub registers the check
	// the branch requires.
	expected int
	// failing is the check of its pull request that failed.
	failing string
	// version is the receiver's.
	version string
	// approved is the Caddyfile a person approved.
	approved string
}

type pull struct {
	branch, head, merged string
	number               int
}

func newRepository(t *testing.T, sites string) *repository {
	g := &repository{estate: newEstate(t), commits: map[string]map[string]string{}, parents: map[string]string{}, changed: map[string]string{},
		branches: map[string]string{}, serving: sites, version: edge.Version, lost: -1, refuses: func(string) (string, string) { return edge.SitesApplied, "" }}
	g.main = g.commit("", map[string]string{"edge": sites, "other": wikiLine})
	g.live = g.does
	return g
}

func (g *repository) commit(parent string, files map[string]string) string {
	sha := fmt.Sprintf("%040d", len(g.commits)+1)
	g.commits[sha], g.parents[sha] = files, parent
	g.changed[sha] = g.changed[parent]
	if g.commits[parent]["edge"] != files["edge"] {
		g.changed[sha] = sha
	}
	return sha
}

func (g *repository) pushes(server, text string) {
	files := maps.Clone(g.commits[g.main])
	files[server] = text
	g.main = g.commit(g.main, files)
}

func (g *repository) does(ask asked) (answered, bool, error) {
	at, query, _ := strings.Cut(ask.request, "?")
	asks, _ := url.ParseQuery(query)
	at = strings.Replace(at, "api.github.com/repos/example/app/", "", 1)
	given := g.reads(at, asks)
	if given == nil {
		if given = g.writes(at, ask.sent); given == nil {
			return answered{}, false, nil
		}
		g.lost--
		if g.lost == -1 {
			return answered{}, true, errors.New("the answer was lost")
		}
	}
	if given.Status == 0 {
		given.Status = http.StatusOK
	}
	return *given, true, nil
}

func says(status int, body any) *answered {
	data, _ := json.Marshal(body)
	return &answered{Status: status, Body: data}
}

func (g *repository) reads(at string, asks url.Values) *answered {
	type o = map[string]any
	switch {
	case at == "GET pulls":
		open := []o{}
		for _, p := range g.pulls {
			if p.merged == "" && asks.Get("head") == "example:"+p.branch {
				open = append(open, o{"number": p.number, "html_url": "https://github.com/example/app/pull", "head": o{"sha": p.head}})
			}
		}
		return says(200, open)
	case asks.Has("before"):
		return says(200, o{"data": o{"repository": o{"object": o{"text": "as it was"}}}})
	case asks.Has("number"):
		checks, pull := []o{}, o{}
		if g.failing != "" {
			checks = append(checks, o{"__typename": "CheckRun", "databaseId": 1, "name": g.failing, "status": "COMPLETED", "conclusion": "FAILURE"})
		}
		for _, p := range g.pulls {
			if strconv.Itoa(p.number) == asks.Get("number") {
				pull = o{"merged": p.merged != "", "mergeCommit": o{"oid": p.merged}, "statusCheckRollup": o{"contexts": o{"nodes": checks}}}
			}
		}
		return says(200, o{"data": o{"repository": o{"defaultBranchRef": o{"name": "main", "target": o{"oid": g.main}}, "pullRequest": pull}}})
	case asks.Has("branch"):
		servers, merged := []o{}, []o{}
		for server, text := range g.commits[g.main] {
			servers = append(servers, o{"name": server, "object": o{"oid": treeOf(text), "entries": []o{
				{"name": edge.SitesName, "object": o{"text": text}},
				{"name": edge.CaddyfileName, "object": o{"text": "import sites.caddy"}},
			}}})
		}
		for _, p := range g.pulls {
			if p.merged != "" && p.branch == asks.Get("branch") {
				merged = []o{{"number": p.number, "mergedAt": "2030-01-01T00:00:01Z", "mergeCommit": o{"oid": p.merged}}}
			}
		}
		return says(200, o{"data": o{"repository": o{"pullRequests": o{"nodes": merged}, "defaultBranchRef": o{"name": "main", "target": o{
			"oid": g.main, "history": o{"nodes": []o{{"oid": g.changed[g.main]}}}, "file": o{"object": o{"entries": servers}}}}}}})
	}
	return nil
}

func (g *repository) writes(at, sent string) *answered {
	var body struct {
		Ref, Sha, Head  string
		Branch          struct{ BranchName string }
		ExpectedHeadOid string
		FileChanges     struct{ Additions []struct{ Contents []byte } }
		Approved        string
	}
	_ = json.Unmarshal([]byte(sent), &body)
	refused := says(http.StatusUnprocessableEntity, nil)
	switch {
	case at == "POST git/refs":
		branch := strings.TrimPrefix(body.Ref, "refs/heads/")
		if g.branches[branch] != "" {
			return refused
		}
		g.branches[branch] = body.Sha
		return says(201, body)
	case strings.HasPrefix(at, "PATCH git/refs/heads/"):
		g.branches[strings.TrimPrefix(at, "PATCH git/refs/heads/")] = body.Sha
		return says(200, body)
	case strings.HasPrefix(at, "DELETE git/refs/heads/"):
		delete(g.branches, strings.TrimPrefix(at, "DELETE git/refs/heads/"))
		return says(204, nil)
	case strings.HasSuffix(at, graphQLCommit):
		files := maps.Clone(g.commits[body.ExpectedHeadOid])
		files["edge"] = string(body.FileChanges.Additions[0].Contents)
		made := g.commit(body.ExpectedHeadOid, files)
		g.branches[body.Branch.BranchName] = made
		for _, p := range g.pulls {
			if p.branch == body.Branch.BranchName && p.merged == "" {
				p.head = made
			}
		}
		return says(200, map[string]any{"data": map[string]any{"createCommitOnBranch": map[string]any{"commit": map[string]string{"oid": made}}}})
	case at == "POST pulls":
		for _, p := range g.pulls {
			if p.branch == body.Head && p.merged == "" {
				return refused
			}
		}
		g.pulls = append(g.pulls, &pull{branch: body.Head, head: g.branches[body.Head], number: len(g.pulls) + 1})
		return says(201, map[string]any{"number": len(g.pulls)})
	case strings.HasSuffix(at, "/merge"):
		if g.merging != nil {
			g.merging()
			g.merging = nil
		}
		if g.expected > 0 {
			g.expected--
			return says(http.StatusMethodNotAllowed, map[string]string{"message": "Required status check is expected."})
		}
		for _, p := range g.pulls {
			if at == fmt.Sprintf("PUT pulls/%d/merge", p.number) && p.merged == "" {
				if g.parents[p.head] != g.main {
					return says(http.StatusMethodNotAllowed, nil)
				}
				g.main = g.commit(g.main, g.commits[p.head])
				p.merged = g.main
				return says(200, map[string]any{"sha": g.main, "merged": true})
			}
		}
	case strings.HasPrefix(at, "PATCH pulls/"):
		g.pulls = slices.DeleteFunc(g.pulls, func(p *pull) bool {
			return at == fmt.Sprintf("PATCH pulls/%d", p.number) && strings.Contains(sent, "closed")
		})
		return says(200, map[string]int{"number": 1})
	case at == "ssh edge "+edge.OperationSitesApply:
		text := g.commits[g.main]["edge"]
		answer := edge.SitesAnswer{Version: g.version, Caddyfile: caddyfileBlob, Commit: g.main, ServedAt: "2030-01-01T00:00:02Z", AnsweredAt: "2030-01-01T00:00:03Z"}
		if answer.Outcome, answer.Reason = g.refuses(text); answer.Outcome == edge.SitesWait && body.Approved == caddyfileBlob {
			answer.Outcome, answer.Reason = edge.SitesApplied, ""
		}
		if answer.Outcome == edge.SitesApplied {
			g.serving = text
		}
		sites, err := edge.ReadSites([]byte(text))
		if err != nil {
			g.t.Error(err)
		}
		for _, site := range sites {
			answer.Sites = append(answer.Sites, edge.SiteAnswer{Name: site.Name, Answers: answer.Outcome == edge.SitesApplied})
		}
		return says(200, answer)
	}
	return nil
}

// treeOf is a git tree, the same for the same text.
func treeOf(text string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(text)))[:40] }

// album is photos.example.com as its line says it, from its port.
func album(port string) *runtime.CaddySite {
	return &runtime.CaddySite{Name: "photos.example.com", Snippet: "app", Upstream: port}
}

// publishes is one publish on the server edge, of the site as it was and is to be.
func (g *repository) publishes(was, now *runtime.CaddySite) (status runtime.CaddyRouteStatus, err error) {
	g.t.Helper()
	spec := runtime.CaddyRouteSpec{ConnectionRef: "edge", Domain: "photos.example.com"}
	var input runtime.Pending_Input
	if err := input.FromPublishInput(runtime.PublishInput{Repository: "example/app", Server: "edge", Was: was, Now: now, Approved: g.approved, Served: "served"}); err != nil {
		g.t.Fatal(err)
	}
	var result Result
	synctest.Test(g.t, func(t *testing.T) {
		result, err = g.controller().caddyPublish(runtime.WithInput(t.Context(), &input), spec, nil)
	})
	if refusal, ok := errors.AsType[*ProviderError](err); ok {
		result.Status = refusal.Status
	}
	return result.Status.(runtime.CaddyRouteStatus), err
}

func (g *repository) mergedFrom(branch string) (merged int) {
	for _, p := range g.pulls {
		if p.merged != "" && strings.HasPrefix(p.branch, branch) {
			merged++
		}
	}
	return merged
}

// Whichever answer of the action's is lost, asked again it ends where it
// would have, the change merged once and each step told; and one the server
// refuses is out of git again, by a merge that says why.
func TestAPublishAskedAgainGoesOnFromWhatItDid(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		was, now      *runtime.CaddySite
		before, after string
	}{
		"put":    {nil, album("2342"), notesLine, notesLine + albumLine},
		"remove": {album("2342"), nil, notesLine + albumLine, notesLine},
	} {
		for _, refused := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, refused %t", name, refused), func(t *testing.T) {
				t.Parallel()
				for lost := -1; ; lost++ {
					g := newRepository(t, c.before)
					g.lost = lost
					ends := c.after
					if refused {
						ends = c.before
						g.refuses = func(sites string) (string, string) {
							if sites == c.after {
								return edge.SitesRefused, "no answer"
							}
							return edge.SitesApplied, ""
						}
					}
					status, err := g.publishes(c.was, c.now)
					if err != nil && status.PutBack == nil {
						status, err = g.publishes(c.was, c.now)
					}
					if g.lost >= 0 {
						return
					}
					if g.commits[g.main]["edge"] != ends || g.serving != ends && !refused {
						t.Fatalf("answer %d lost, and git holds %q, served %q: %v", lost, g.commits[g.main]["edge"], g.serving, err)
					}
					// What the server put back is never told as served.
					if status.Merged == nil || refused == (status.Served != nil) || status.Answered == nil || status.Folder != treeOf(ends) ||
						!refused && status.Served.Tree != status.Folder || refused != (err != nil) || refused != (status.PutBack != nil) || refused && !strings.Contains(status.PutBack.Reason, "no answer") {
						t.Fatalf("answer %d lost: %v, told %+v", lost, err, status)
					}
					if merged := g.mergedFrom(sitesBranch + "edge/" + name); !refused && merged != 1 {
						t.Fatalf("answer %d lost, and it merged %d times", lost, merged)
					}
				}
			})
		}
	}
}

// What changes on the default branch while HQ's change is on its way stays.
func TestAPublishKeepsWhatMovedUnderIt(t *testing.T) {
	t.Parallel()
	g := newRepository(t, notesLine)
	added := "import app board.example.com 8070\n"
	g.merging = func() { g.pushes("edge", notesLine+added) }
	if _, err := g.publishes(nil, album("2342")); err != nil || g.commits[g.main]["edge"] != notesLine+added+albumLine {
		t.Errorf("git holds %q: %v", g.commits[g.main]["edge"], err)
	}
}

// GitHub refuses the merge until the check its branch's rules require has
// passed: the same one is asked again, one whose check fails is told by that
// check's name, and one HQ gives up on is closed.
func TestAPublishWaitsForTheCheckGitHubExpects(t *testing.T) {
	t.Parallel()
	g := newRepository(t, notesLine)
	g.expected = 12
	if status, err := g.publishes(nil, album("2342")); err != nil || status.Merged == nil || len(g.commits) != 3 || len(g.pulls) != 1 {
		t.Errorf("registered late: %v, told %+v, %d commits", err, status, len(g.commits))
	}
	g = newRepository(t, notesLine)
	g.expected = 1000
	at := g.main
	status, err := g.publishes(nil, album("2342"))
	if err == nil || !strings.Contains(err.Error(), "check is expected") || g.main != at || len(g.pulls)+len(g.branches) != 0 {
		t.Errorf("never registered: %v, told %+v, %d open", err, status, len(g.pulls))
	}
	g = newRepository(t, notesLine)
	g.expected, g.failing = 1000, "Sites"
	_, err = g.publishes(nil, album("2342"))
	if err == nil || !strings.Contains(err.Error(), "fails its check: Sites") || len(g.pulls)+len(g.branches) != 0 {
		t.Errorf("failed: %v, %d open", err, len(g.pulls))
	}
}

// A server that waits for a person has done what it could, and is told by the
// Caddyfile it waits for, whatever commit holds it.
func TestAPublishThatWaitsHasNotFailed(t *testing.T) {
	t.Parallel()
	g := newRepository(t, notesLine)
	g.version = "1"
	g.refuses = func(string) (string, string) { return edge.SitesWait, "the Caddyfile changed" }
	status, err := g.publishes(nil, album("2342"))
	if err != nil || status.WaitsFor != caddyfileBlob || status.Served != nil || status.PutBack != nil || g.commits[g.main]["edge"] != notesLine+albumLine ||
		status.Caddyfile.Was != "as it was" || status.Caddyfile.Now != "import sites.caddy" || status.Receiver == "" {
		t.Errorf("waiting: %v, told %+v, git holds %q", err, status, g.commits[g.main]["edge"])
	}
	// Approved by what it said it waits for, it serves that, though another commit came between.
	g.pushes("other", notesLine)
	g.approved = status.WaitsFor
	if status, err = g.publishes(nil, nil); err != nil || status.Served == nil || status.WaitsFor != "" || g.serving != notesLine+albumLine {
		t.Errorf("approved: %v, told %+v, serves %q", err, status, g.serving)
	}
}

// What Caddy printed as it refused a file may quote a secret of it.
func TestCaddysOwnWordsAreNotTold(t *testing.T) {
	t.Parallel()
	for reason, want := range map[string]string{
		"no answer through Caddy from photos.example.com":                                    "no answer through Caddy from photos.example.com",
		"caddy adapt: adapting config using caddyfile: /tmp/Caddyfile:12: unknown 'hunter2'": "caddy adapt failed at Caddyfile:12",
		"caddy reload: hunter2": "caddy reload failed",
	} {
		if got := refusalSaid(reason); got != want {
			t.Errorf("%q, want %q", got, want)
		}
	}
}

// A name another server holds, a site git holds another way than whoever asked
// saw it, and a second line are not the change's place to take.
func TestAPublishWritesOnlyWhatItReplaces(t *testing.T) {
	t.Parallel()
	twoLines := album("2342")
	twoLines.Note = "Album\n" + strings.TrimSpace(wikiLine)
	for name, c := range map[string]struct {
		edge, other string
		was, now    *runtime.CaddySite
		told        string
	}{
		"on another server":       {notesLine, albumLine, nil, album("2342"), "on other already"},
		"signed in since":         {signedInLine, wikiLine, album("2342"), album("2343"), "another way"},
		"put there since":         {signedInLine, wikiLine, nil, album("2342"), "another way"},
		"removed, changed since":  {signedInLine, wikiLine, album("2342"), nil, "another way"},
		"a note of two lines":     {notesLine, wikiLine, nil, twoLines, "is not a site"},
		"another server's unread": {notesLine, "site", nil, album("2342"), "could already hold"},
		"its own file unread":     {"site", wikiLine, nil, album("2342"), "could not be read"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			g := newRepository(t, c.edge)
			g.pushes("other", c.other)
			at := g.main
			status, err := g.publishes(c.was, c.now)
			if err == nil || !strings.Contains(err.Error(), c.told) || g.main != at || len(g.branches) != 0 {
				t.Errorf("%v, told %+v", err, status)
			}
		})
	}
}

// Only the site asked for changes, and the comment directly above it. Any
// other comment stays, and becomes no other site's.
func TestOnlyTheSiteAskedForChanges(t *testing.T) {
	t.Parallel()
	noted := edge.Site{Name: "photos.example.com", Snippet: "app", Upstream: "2342", Note: "Album"}
	bare := noted
	bare.Note = ""
	for name, c := range map[string]struct {
		text string
		put  *edge.Site
		want string
	}{
		"new, after a comment apart": {"# Apart\n", &bare, "# Apart\n\n" + albumLine},
		"moved, its note with it":    {notesLine + "# Old\nimport app photos.example.com 1111\n" + wikiLine, &noted, notesLine + "# Album\n" + albumLine + wikiLine},
		"gone, its note with it":     {"# Apart\n# Album\n" + albumLine + notesLine, nil, "# Apart\n\n" + notesLine},
		"gone, the last one":         {albumLine, nil, ""},
	} {
		sites, err := edge.ReadSites([]byte(c.text))
		if got := withSite(c.text, siteNamed(sites, noted.Name), c.put); err != nil || got != c.want {
			t.Errorf("%s: %q, want %q: %v", name, got, c.want, err)
		}
	}
}

// A server whose file of sites cannot be read keeps its place, and says why by
// the line.
func TestAServerWhoseSitesCannotBeReadSaysWhy(t *testing.T) {
	t.Parallel()
	for sites, problem := range map[string]string{albumLine: "", albumLine + "import app Notes.example.com 8080\n": "line 2"} {
		said, _ := json.Marshal(map[string]any{"object": map[string]any{"entries": []any{
			map[string]any{"name": "edge", "object": map[string]any{"oid": "t", "entries": []any{
				map[string]any{"name": edge.SitesName, "object": map[string]any{"text": sites}},
				map[string]any{"name": edge.CaddyfileName, "object": map[string]any{"text": "(app) {\n}\n"}},
			}}},
			map[string]any{"name": "docs", "object": map[string]any{"entries": []any{}}},
		}}})
		var folders frontFolders
		if err := json.Unmarshal(said, &folders); err != nil {
			t.Fatal(err)
		}
		servers := folders.servers()
		if len(servers) != 1 || (servers[0].Problem == "") != (problem == "") || !strings.Contains(servers[0].Problem, problem) || !slices.Equal(servers[0].Snippets, []string{"app"}) {
			t.Errorf("%q: %+v", sites, servers)
		}
	}
}
