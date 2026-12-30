package providers

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"net/url"
	"reflect"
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
	signedInLine = "import sso photos.example.com 2342\n"
	// caddyfileBlob is what git names the Caddyfile.
	caddyfileBlob = "e612144659b8c954df1d0e35a7ceaf64360d8edb"
	caddyfileText = "import sites.caddy"
	// sharingText is a Caddyfile that imports the shared file.
	sharingText = "import shared.caddy\nimport sites.caddy"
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
	// caddyfile is the Caddyfile the server holds, version its receiver's, and
	// compares that HQ asks only what a load would wait for.
	caddyfile, version string
	compares           bool
	// shares is git's shared file and shared the server's, "" for none: with one,
	// the Caddyfile of each imports it.
	shares, shared string
	// restless is that the server takes no approval, naming another each time.
	restless bool
	// refuses is why the server refuses a file, "" where it takes it.
	refuses func(sites string) (outcome, reason string)
	// lost is which write's answer is lost, counted down to it, and dies that
	// its worker stopped there: nothing it asks after is done.
	lost       int
	dies, dead bool
	// operation is the one a publish is asked by.
	operation string
	// silent is how many reads are not answered.
	silent int
	// merging runs once, as the first merge is asked for.
	merging func()
	// expected is how many merges are refused before GitHub registers the check
	// the branch requires.
	expected int
	// failing is the check of its pull request that failed.
	failing string
	// approved is what a person approved, unheld that no commit ever held the
	// server's Caddyfile, and unread is GitHub's answer to asking for it.
	approved string
	unheld   bool
	unread   int
	// folder is what the server judged in place of its own.
	folder string
	// must is the site the server was told has to answer.
	must string
	// author is whose decision it is, and made whom each merge is by.
	author *runtime.GitHubAuthor
	made   []runtime.GitHubMadeAs
	sent   []asked
	// ended is that HQ was told the person's grant ended, and grant the one it
	// holds.
	ended bool
	grant string
	// asking is the credential the request under way came by.
	asking string
}

// landedWords is what HQ says of each change, which GitHub here takes no pull
// request and no merge without.
const landedWords = "- Site: `photos.example.com`"

type pull struct {
	branch, title, head, merged string
	number                      int
	by                          map[string]any
}

func newRepository(t *testing.T, sites string) *repository {
	g := &repository{estate: newEstate(t), commits: map[string]map[string]string{}, parents: map[string]string{}, changed: map[string]string{},
		branches: map[string]string{}, serving: sites, caddyfile: caddyfileText, version: edge.Version, lost: -1, operation: "asked", refuses: func(string) (string, string) { return edge.SitesApplied, "" }}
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

// judged is what git names the files the server edge is to load.
func (g *repository) judged() edge.Files {
	if g.shares == "" {
		return edge.Files{Caddyfile: caddyfileBlob, Sites: blobOf(g.commits[g.main]["edge"])}
	}
	return edge.Files{Caddyfile: blobOf(sharingText), Shared: blobOf(g.shares), Sites: blobOf(g.commits[g.main]["edge"])}
}

// stood is what git names the files the server holds.
func (g *repository) stood() edge.Files {
	files := edge.Files{Caddyfile: blobOf(g.caddyfile), Sites: blobOf(g.serving)}
	if g.shared != "" {
		files.Shared = blobOf(g.shared)
	}
	return files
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
	if g.dead {
		return answered{}, true, errors.New("its worker stopped")
	}
	g.asking = ask.credential
	given := g.reads(at, asks)
	if given != nil && g.silent > 0 {
		g.silent--
		return answered{}, true, errors.New("the read was not answered")
	}
	if given == nil {
		if given = g.writes(at, ask.sent); given == nil {
			return answered{}, false, nil
		}
		g.lost--
		if g.lost == -1 {
			g.dead = g.dies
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
	case at == "ssh edge "+edge.OperationRoutes:
		return says(200, o{"version": g.version, "running": true, "installed": g.stood()})
	case at == "GET pulls":
		open := []o{}
		for _, p := range g.pulls {
			if p.merged == "" && asks.Get("head") == "example:"+p.branch {
				open = append(open, o{"number": p.number, "html_url": "https://github.com/example/app/pull", "head": o{"sha": p.head}})
			}
		}
		return says(200, open)
	case asks.Has("b0"):
		held := o{"b0": o{"text": g.caddyfile}, "b1": o{"text": g.serving}, "b2": o{"text": g.shared}}
		if g.unheld {
			held["b0"] = nil
		}
		return says(max(g.unread, 200), o{"data": o{"repository": held}})
	case asks.Has("number"):
		checks, pull := []o{}, o{}
		if g.failing != "" {
			checks = append(checks, o{"__typename": "CheckRun", "databaseId": 1, "name": g.failing, "status": "COMPLETED", "conclusion": "FAILURE"})
		}
		for _, p := range g.pulls {
			if strconv.Itoa(p.number) == asks.Get("number") {
				pull = o{"merged": p.merged != "", "mergeCommit": o{"oid": p.merged}, "mergedBy": p.by, "statusCheckRollup": o{"contexts": o{"nodes": checks}}}
			}
		}
		return says(200, o{"data": o{"repository": o{"defaultBranchRef": o{"name": "main", "target": o{"oid": g.main}}, "pullRequest": pull}}})
	case asks.Has("folder"):
		servers, caddyfile := []o{}, caddyfileText
		if g.shares != "" {
			caddyfile = sharingText
			servers = append(servers, o{"name": edge.SharedName, "object": o{"oid": blobOf(g.shares), "text": g.shares}})
		}
		for server, text := range g.commits[strings.TrimSuffix(asks.Get("folder"), ":"+edge.ReverseProxy)] {
			servers = append(servers, o{"name": server, "object": o{"entries": []o{
				{"name": edge.SitesName, "object": o{"oid": blobOf(text), "text": text}},
				{"name": edge.CaddyfileName, "object": o{"oid": blobOf(caddyfile), "text": caddyfile}},
			}}})
		}
		return says(200, o{"data": o{"repository": o{"files": o{"entries": servers}}}})
	case asks.Has("path"):
		merged := []o{}
		for _, p := range g.pulls {
			if p.merged != "" && p.merged == g.changed[g.main] {
				merged = []o{{"number": p.number, "title": p.title, "mergedAt": "2030-01-01T00:00:01Z", "mergeCommit": o{"oid": p.merged}}}
			}
		}
		return says(200, o{"data": o{"repository": o{"defaultBranchRef": o{"name": "main", "target": o{
			"oid": g.main, "history": o{"nodes": []o{{"oid": g.changed[g.main], "associatedPullRequests": o{"nodes": merged}}}}}}}}})
	}
	return nil
}

func (g *repository) writes(at, sent string) *answered {
	var body struct {
		Ref, Sha, Head  string
		Branch          struct{ BranchName string }
		ExpectedHeadOid string
		FileChanges     struct{ Additions []struct{ Contents []byte } }
		Approved, Must  string
		Body, Title     string
		Message         string `json:"commit_message"`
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
	case at == "POST pulls" && body.Body == landedWords:
		for _, p := range g.pulls {
			if p.branch == body.Head && p.merged == "" {
				return refused
			}
		}
		g.pulls = append(g.pulls, &pull{branch: body.Head, title: body.Title, head: g.branches[body.Head], number: len(g.pulls) + 1})
		return says(201, map[string]any{"number": len(g.pulls)})
	case strings.HasSuffix(at, "/merge") && body.Message == landedWords:
		if g.merging != nil {
			g.merging()
			g.merging = nil
		}
		if g.expected > 0 {
			g.expected--
			return says(http.StatusMethodNotAllowed, map[string]string{"message": "Required status check is expected."})
		}
		for _, p := range g.pulls {
			if at != fmt.Sprintf("PUT pulls/%d/merge", p.number) || p.merged != "" {
				continue
			}
			if g.parents[p.head] != g.main {
				return says(http.StatusMethodNotAllowed, nil)
			}
			g.main = g.commit(g.main, g.commits[p.head])
			p.merged, p.by = g.main, map[string]any{"__typename": "Bot", "login": "hq-example"}
			if g.asking == "Bearer "+narrowed {
				p.by = map[string]any{"__typename": "User", "login": "example-person"}
			}
			return says(200, map[string]any{"sha": g.main, "merged": true})
		}
		return says(http.StatusMethodNotAllowed, nil)
	case strings.HasPrefix(at, "PATCH pulls/"):
		g.pulls = slices.DeleteFunc(g.pulls, func(p *pull) bool {
			return at == fmt.Sprintf("PATCH pulls/%d", p.number) && strings.Contains(sent, "closed")
		})
		return says(200, map[string]int{"number": 1})
	case at == "ssh edge "+edge.OperationSitesApply:
		text := g.commits[g.main]["edge"]
		g.must = body.Must
		answer := edge.SitesAnswer{Version: g.version, Commit: g.main, Judged: g.judged(), Stood: g.stood(), ServedAt: "2030-01-01T00:00:02Z", AnsweredAt: "2030-01-01T00:00:03Z"}
		reviewed := answer.Judged.Reviewed() == answer.Stood.Reviewed()
		answer.Judged.Sites += g.folder
		outcome, reason := g.refuses(text)
		lost := edge.Loses("", g.serving, text)
		name := edge.Approval(g.judged(), lost)
		if g.restless {
			name = blobOf(strconv.Itoa(len(g.sent)))
		}
		if body.Approved != name && (!reviewed || len(lost) != 0) {
			outcome, reason, answer.WaitsFor = edge.SitesWait, "", name
		}
		if answer.Outcome = outcome; reason != "" {
			answer.Fault = &edge.Fault{Said: reason}
		}
		if answer.Outcome == edge.SitesApplied {
			g.serving, g.shared, g.caddyfile = text, g.shares, caddyfileText
			if g.shares != "" {
				g.caddyfile = sharingText
			}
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

func blobOf(text string) string { return edge.Blob([]byte(text)) }

// album is photos.example.com as its line says it, from its port.
func album(port string) *runtime.CaddySite {
	return &runtime.CaddySite{Name: "photos.example.com", Snippet: "app", Upstream: port}
}

// pictures is that site under another name.
var pictures = &runtime.CaddySite{Name: "pictures.example.com", Snippet: "app", Upstream: "2342"}

// publishes is one publish on the server edge, of the site as it was and is to be.
func (g *repository) publishes(was, now *runtime.CaddySite) (status runtime.CaddyRouteStatus, err error) {
	g.t.Helper()
	spec := runtime.CaddyRouteSpec{ConnectionRef: "edge", Domain: "photos.example.com"}
	var input runtime.Pending_Input
	if err := input.FromPublishInput(runtime.PublishInput{Repository: "example/app", Server: "edge", Was: was, Now: now, Approved: g.approved, Compares: g.compares, Body: landedWords}); err != nil {
		g.t.Fatal(err)
	}
	pending := runtime.Pending{Operation: &runtime.Operation{ID: g.operation}, OptedIn: g.plan.OptedIn, Input: &input, Author: g.author}
	var result Result
	synctest.Test(g.t, func(t *testing.T) {
		result, err = g.controller().caddyPublish(g.named(runtime.WithPending(t.Context(), pending)), spec, nil)
	})
	if refusal, ok := errors.AsType[*ProviderError](err); ok {
		result.Status = refusal.Status
	}
	return result.Status.(runtime.CaddyRouteStatus), err
}

// Whichever answer of the action's is lost, asked again it ends where it
// would have, the change merged once and each step told; and one the server
// refuses is out of git again, by a merge that says why. The same operation is
// asked again once its worker stopped, and goes on with the pull request it
// left; another asks for the change where that one ended.
func TestAPublishAskedAgainGoesOnFromWhatItDid(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		was, now      *runtime.CaddySite
		before, after string
	}{
		"put":    {nil, album("2342"), notesLine, notesLine + "\n" + albumLine},
		"remove": {album("2342"), nil, notesLine + "\n" + albumLine, notesLine},
		"rename": {album("2342"), pictures, notesLine + "\n" + albumLine, notesLine + "\nimport app pictures.example.com 2342\n"},
	} {
		for i := range 4 {
			refused, stopped := i%2 == 1, i > 1
			t.Run(fmt.Sprintf("%s, refused %t, stopped %t", name, refused, stopped), func(t *testing.T) {
				t.Parallel()
				for lost := -1; ; lost++ {
					g := newRepository(t, c.before)
					g.lost, g.dies = lost, stopped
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
						if !g.dead {
							g.operation = "another"
						}
						g.dead = false
						status, err = g.publishes(c.was, c.now)
					}
					if g.lost >= 0 {
						return
					}
					if g.commits[g.main]["edge"] != ends || g.serving != ends && !refused {
						t.Fatalf("answer %d lost, and git holds %q, served %q: %v", lost, g.commits[g.main]["edge"], g.serving, err)
					}
					// What the server put back is never told as applied, and only a site it is to serve has to answer.
					if status.Merged == nil || refused == (status.Applied != nil) || status.Answered == nil || status.Judged.Sites != blobOf(c.after) || (g.must == "") != (c.now == nil) ||
						refused != (err != nil) || refused != (status.PutBack != nil) || refused && (status.Refused.Said != "no answer" || !strings.Contains(err.Error(), "no answer")) {
						t.Fatalf("answer %d lost: %v, told %+v", lost, err, status)
					}
					if left := slices.ContainsFunc(g.pulls, func(p *pull) bool { return p.merged == "" }); left || !refused && len(g.pulls) != 1 {
						t.Fatalf("answer %d lost, and it opened %d, one left %t", lost, len(g.pulls), left)
					}
				}
			})
		}
	}
}

// A site another's pull request put there is not HQ's to take out, though the
// server refuses it.
func TestAPublishUndoesNoOthersChange(t *testing.T) {
	t.Parallel()
	g := newRepository(t, notesLine)
	g.pushes("edge", notesLine+"\n"+albumLine)
	g.pulls = []*pull{{title: "Add the album", merged: g.main, number: 1}}
	g.refuses = func(string) (string, string) { return edge.SitesRefused, "no answer" }
	if status, err := g.publishes(nil, album("2342")); err == nil || status.Merged != nil || status.PutBack != nil || g.commits[g.main]["edge"] != notesLine+"\n"+albumLine {
		t.Errorf("told %+v, git holds %q: %v", status, g.commits[g.main]["edge"], err)
	}
}

// What changes on the default branch while HQ's change is on its way stays.
func TestAPublishKeepsWhatMovedUnderIt(t *testing.T) {
	t.Parallel()
	g := newRepository(t, notesLine)
	added := "import app board.example.com 8070\n"
	g.merging = func() { g.pushes("edge", notesLine+added) }
	if _, err := g.publishes(nil, album("2342")); err != nil || g.commits[g.main]["edge"] != notesLine+added+"\n"+albumLine {
		t.Errorf("git holds %q: %v", g.commits[g.main]["edge"], err)
	}
}

// A merge whose answer is lost, and the read of it after, is one git may hold,
// so it is asked about again before it is told as failed.
func TestAMergeNobodyAnsweredForIsAskedAbout(t *testing.T) {
	t.Parallel()
	g := newRepository(t, notesLine)
	g.merging = func() { g.lost, g.silent = 0, 1 }
	if status, err := g.publishes(nil, album("2342")); err != nil || status.Merged == nil || g.commits[g.main]["edge"] != notesLine+"\n"+albumLine {
		t.Errorf("told %+v, git holds %q: %v", status, g.commits[g.main]["edge"], err)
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

// A server that waits for a person has done what it could, and is told by what
// it waits for, whatever commit holds it.
func TestAPublishThatWaitsHasNotFailed(t *testing.T) {
	t.Parallel()
	g := newRepository(t, notesLine)
	g.caddyfile = "as it was"
	status, err := g.publishes(nil, album("2342"))
	if err != nil || status.WaitsFor != caddyfileBlob || status.Applied != nil || status.PutBack != nil || g.commits[g.main]["edge"] != notesLine+"\n"+albumLine ||
		*status.Changes.Was != (runtime.CaddyFiles{Caddyfile: "as it was", Sites: notesLine}) || status.Changes.Now.Caddyfile != "import sites.caddy" {
		t.Errorf("waiting: %v, told %+v, git holds %q", err, status, g.commits[g.main]["edge"])
	}
	// A Caddyfile no commit ever held is not made up, and one that could not be read asks nobody to approve.
	g.unheld = true
	if status, err = g.publishes(nil, album("2342")); err != nil || status.WaitsFor == "" || status.Changes.Was != nil {
		t.Errorf("held by no commit: %v, told %+v", err, status)
	}
	g.unread = http.StatusBadGateway
	if status, err = g.publishes(nil, album("2342")); err == nil || status.WaitsFor != "" {
		t.Errorf("not read: %v, told %+v", err, status)
	}
	// One that takes its own name for nothing is asked with it once.
	restless := newRepository(t, albumLine)
	restless.restless = true
	if status, err := restless.publishes(album("2342"), nil); err != nil || status.WaitsFor == "" || restless.serving != albumLine {
		t.Errorf("restless: %v, told %+v", err, status)
	}
	// Approved by what it said it waits for, it serves that, though another commit came between.
	g.pushes("other", notesLine)
	g.approved = caddyfileBlob
	if status, err = g.publishes(nil, nil); err != nil || status.Applied == nil || status.WaitsFor != "" || g.serving != notesLine+"\n"+albumLine {
		t.Errorf("approved: %v, told %+v, serves %q", err, status, g.serving)
	}
}

// A change asked in HQ is approved there, and what somebody else took from the
// server's sites beside it is not. Compared alone it waits by the same name, the
// one its receiver knows, and nothing is loaded.
func TestWhatAnotherTookFromTheSitesWaitsBesideAChange(t *testing.T) {
	t.Parallel()
	stood, repointed := notesLine+"\n"+albumLine, notesLine+"\nimport app photos.example.com 1111\n"
	for name, c := range map[string]struct {
		pushed   string
		was, now *runtime.CaddySite
		waits    bool
		// shares and shared are git's shared file and the server's.
		shares, shared string
	}{
		"another site gone, beside a change":  {albumLine, album("2342"), album("1111"), true, "", ""},
		"another site gone, beside a removal": {albumLine, album("2342"), nil, true, "", ""},
		"the site itself moved since":         {repointed, album("1111"), album("3333"), true, "", ""},
		"the change in git already":           {repointed, album("2342"), album("1111"), false, "", ""},
		"the shared file changed beside it":   {repointed, album("2342"), album("1111"), true, "# newer", "# older"},
		"the shared file as it stood":         {repointed, album("2342"), album("1111"), false, "# older", "# older"},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			g := newRepository(t, stood)
			if g.shares, g.shared = c.shares, c.shared; c.shared != "" {
				g.caddyfile = sharingText
			}
			g.pushes("edge", c.pushed)
			status, err := g.publishes(c.was, c.now)
			if err != nil || (status.WaitsFor != "") != c.waits || (g.serving == stood) != c.waits {
				t.Fatalf("%v, told %+v, serves %q", err, status, g.serving)
			}
			if !c.waits {
				return
			}
			if status.Changes.Now.Shared != c.shares || status.Changes.Was.Shared != c.shared {
				t.Errorf("shows %+v", status.Changes)
			}
			g.compares = true
			compared, err := g.publishes(nil, nil)
			if err != nil || compared.WaitsFor != status.WaitsFor || *compared.Changes.Was != *status.Changes.Was || compared.Applied != nil || g.serving != stood {
				t.Errorf("compared: %v, told %+v, serves %q", err, compared, g.serving)
			}
			g.version = "10"
			if compared, err = g.publishes(nil, nil); err != nil || compared.WaitsFor != g.judged().Caddyfile {
				t.Errorf("compared with an older receiver: %v, told %+v", err, compared)
			}
			if c.shares != "" {
				g.compares = false
				if _, err = g.publishes(nil, nil); err == nil || !strings.Contains(err.Error(), "cannot load shared.caddy yet: install the receiver") {
					t.Errorf("asked of an older receiver: %v", err)
				}
				g.version = edge.Version
			}
			g.compares, g.approved = false, status.WaitsFor
			if status, err = g.publishes(c.was, c.now); err != nil || status.Applied == nil || g.serving != g.commits[g.main]["edge"] {
				t.Errorf("approved: %v, told %+v, serves %q", err, status, g.serving)
			}
		})
	}
}

// A server that could not judge a change, or judged another folder, leaves it
// in git to be asked again.
func TestAChangeNobodyRuledOnStaysInGit(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct{ outcome, folder, says string }{
		"it failed":      {edge.SitesFailed, "", "Caddy is not running"},
		"another folder": {edge.SitesApplied, "another", "does not serve"},
	} {
		g := newRepository(t, notesLine)
		g.folder = c.folder
		g.refuses = func(string) (string, string) { return c.outcome, "Caddy is not running" }
		status, err := g.publishes(nil, album("2342"))
		if err == nil || !strings.Contains(err.Error(), c.says) || status.Merged == nil || status.Applied != nil || status.PutBack != nil || g.commits[g.main]["edge"] != notesLine+"\n"+albumLine {
			t.Errorf("%s: %v, told %+v, git holds %q", name, err, status, g.commits[g.main]["edge"])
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
		"on another server":       {notesLine, albumLine, nil, album("2342"), "already on other"},
		"signed in since":         {signedInLine, wikiLine, album("2342"), album("2343"), "changed since you opened it"},
		"put there since":         {signedInLine, wikiLine, nil, album("2342"), "changed since you opened it"},
		"removed, changed since":  {signedInLine, wikiLine, album("2342"), nil, "changed since you opened it"},
		"a name another has":      {albumLine + "import app pictures.example.com 1111\n", wikiLine, album("2342"), pictures, "already on edge"},
		"a name of another's":     {albumLine, "import app pictures.example.com 1111\n", album("2342"), pictures, "already on other"},
		"a note of two lines":     {notesLine, wikiLine, nil, twoLines, "is not a valid site"},
		"another server's unread": {notesLine, "site", nil, album("2342"), "may already list"},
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
		"new, in its place by name":  {"# About\n\n" + notesLine + "\n# Wiki\n" + wikiLine, &noted, "# About\n\n" + notesLine + "\n# Album\n" + albumLine + "\n# Wiki\n" + wikiLine},
		"new, before the first":      {"# About\n\n# Wiki\n" + wikiLine, &noted, "# About\n\n# Album\n" + albumLine + "\n# Wiki\n" + wikiLine},
		"gone, its empty line too":   {notesLine + "\n# Album\n" + albumLine + "\n" + wikiLine, nil, notesLine + "\n" + wikiLine},
		"gone, from the end":         {notesLine + "\n# Album\n" + albumLine, nil, notesLine},
	} {
		sites, err := edge.ReadSites([]byte(c.text))
		if got := withSite(c.text, siteNamed(sites, noted.Name), c.put); err != nil || got != c.want {
			t.Errorf("%s: %q, want %q: %v", name, got, c.want, err)
		}
	}
}

// A server whose file of sites cannot be read, or is gone, keeps its place, and
// says why, by the line where one is why.
func TestAServerWhoseSitesCannotBeReadSaysWhy(t *testing.T) {
	t.Parallel()
	file := func(name, text string) any {
		return map[string]any{"name": name, "object": map[string]any{"oid": blobOf(text), "text": text}}
	}
	const app = "(app) {\n\t{args[0]} {args[1]}\n}\n"
	alone := app + "import sites.caddy\n"
	// The shared file holds the options, a whole site and the certificate, and either file a kind of site.
	const either = "import shared.caddy\n{\n\timport options\n}\n(sso) {\n\t{args[0]} {args[1]}\n\timport https\n}\nimport sites.caddy\nimport health\n"
	const shared = "(options) {\n\tadmin off\n}\n(health) {\n\thttp://127.0.0.1 {\n\t\trespond ok\n\t}\n}\n(https) {\n\ttls /certs/a.pem /certs/a.key\n}\n" + app
	for name, c := range map[string]struct {
		files     []any
		fault     *runtime.CaddyFault
		caddyfile string
		// above is each file beside the servers' folders.
		above    []any
		snippets []string
	}{
		"read":     {[]any{file(edge.SitesName, albumLine)}, nil, alone, nil, []string{"app"}},
		"shared":   {[]any{file(edge.SitesName, albumLine)}, nil, either, []any{file(edge.SharedName, shared)}, []string{"app", "sso"}},
		"unshared": {[]any{file(edge.SitesName, albumLine), file(edge.SharedName, app)}, &runtime.CaddyFault{File: edge.CaddyfileName, Line: 1, Said: "line 1 of Caddyfile imports shared.caddy, which is not in reverse-proxy: add the file there, or take out the line"}, sharingText, nil, []string{}},
		"unread":   {[]any{file(edge.SitesName, albumLine+"import app Notes.example.com 8080\n")}, &runtime.CaddyFault{File: edge.SitesName, Line: 2, Said: "line 2 of sites.caddy is not a site, a comment or empty"}, alone, nil, []string{"app"}},
		"no sites": {nil, &runtime.CaddyFault{Said: "sites.caddy is missing from its folder"}, alone, nil, []string{"app"}},
	} {
		said, _ := json.Marshal(map[string]any{"object": map[string]any{"entries": append(c.above,
			map[string]any{"name": "edge", "object": map[string]any{"entries": append(c.files, file(edge.CaddyfileName, c.caddyfile))}},
			map[string]any{"name": "docs", "object": map[string]any{"entries": []any{}}},
		)}})
		var folders serverFolders
		if err := json.Unmarshal(said, &folders); err != nil {
			t.Fatal(err)
		}
		servers := folders.servers()
		if len(servers) != 1 || !reflect.DeepEqual(servers[0].Fault, c.fault) || !slices.Equal(servers[0].Snippets, c.snippets) || servers[0].Files.Caddyfile == "" || (servers[0].Files.Shared == "") != (c.above == nil) ||
			(servers[0].Certificates["sso"] == "/certs/a.pem") != (c.above != nil) {
			t.Errorf("%s: %+v", name, servers)
		}
	}
}

// HQ warns of a certificate that is missing only where the server's own snippet asks for a file.
func TestASnippetIsReadForTheCertificateFileItAsksFor(t *testing.T) {
	found := certificateFiles(`(site) {
	tls /certs/fullchain.pem /certs/privkey.pem
	import answers
}
(answers) {
	import site
}
(app) {
	{args[0]} {
		import site
	}
}
(private_ca) {
	{args[0]} {
		tls /certs/{args[0]}.pem {args[1]}.pem
	}
}
(internal) {
	{args[0]} {
		tls internal { # none
			protocols tls1.3
		}
	}
}
(issued) {
	{args[0]} {
		tls ops@example.com # its account
	}
}
elsewhere.example.com {
	tls /certs/other.pem /certs/other.pem
}
`, []string{"app", "private_ca", "internal", "issued"})
	if want := map[string]string{"app": "/certs/fullchain.pem", "private_ca": "/certs/{args[0]}.pem"}; !maps.Equal(found, want) {
		t.Errorf("reads %v, not %v", found, want)
	}
}
