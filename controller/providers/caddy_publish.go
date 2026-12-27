package providers

import (
	"cmp"
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A site on a server's Caddy as a line in git, published: the line is
// committed, merged and served by one action. What it may touch is fixed here,
// whatever HQ asks:
//
//   - only a repository HQ's update plan names;
//   - only the sites file of a server that has one there (sitesFile);
//   - only the one site it was asked for, and the note above it (withSite),
//     under another name too where no server has that, and only while git holds
//     that site as whoever asked saw it;
//   - only a site edge.Site.Holds admits, in a file edge.ReadSites accepts,
//     which is what the server judges it by again;
//   - only from a branch under sitesBranch, onto the head it read.
//
// The server reads the repository for itself (edge's sites:apply), so nothing
// this action tells it can put another text there.

// sitesBranch begins every branch a site's change is merged from.
const sitesBranch = "hq/sites/"

// putBackVerb names the branch that undoes a change.
const putBackVerb = "back"

// sitesFile is a server's file of sites.
func sitesFile(server string) string { return edge.FrontDoor + "/" + server + "/" + edge.SitesName }

// mergeWait is how long a pull request of its own is given to pass the checks
// its branch's rules require, which judge the files it changes.
const mergeWait = 60 * time.Second

// closeWait is how long closing one takes at most, once whatever asked has ended.
const closeWait = 15 * time.Second

// githubContentsRead is what the token handed to a server holds.
var githubContentsRead = githubapi.AppPermissions{Contents: githubapi.AppPermissionsContentsRead}

// frontQuery asks for every server's sites at the default branch's head, the
// commit that last changed one server's, and the last pull request merged from
// a change's branch, so a change asked for again finds what it did.
const frontQuery = `query($owner: String!, $name: String!, $path: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name target { ... on Commit {
      oid
      history(first: 1, path: $path) { nodes { oid } }
      ` + frontTree + `
    } } }
    pullRequests(headRefName: $branch, states: [MERGED], first: 1, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { number url mergedAt mergeCommit { oid } }
    }
  }
}`

// frontStoodQuery asks for two files by what git names them, null for one no
// commit ever held.
const frontStoodQuery = `query($owner: String!, $name: String!, $caddyfile: GitObjectID!, $sites: GitObjectID!) {
  repository(owner: $owner, name: $name) {
    caddyfile: object(oid: $caddyfile) { ... on Blob { text isTruncated } }
    sites: object(oid: $sites) { ... on Blob { text isTruncated } }
  }
}`

// frontTree is every file of each server's Caddy folder, as part of a commit.
const frontTree = `file(path: "` + edge.FrontDoor + `") ` + serverFiles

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

// front is what frontQuery answers.
type front struct {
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

// blobs is what git names each of the two files.
func (f serverFolder) blobs() runtime.CaddyFiles {
	return runtime.CaddyFiles{Caddyfile: f[edge.CaddyfileName].Oid, Sites: f[edge.SitesName].Oid}
}

func (f serverFolder) text(name string) (string, error) {
	file, kept := f[name]
	if !kept {
		return "", &ProviderError{Message: "its folder keeps no " + name}
	}
	return file.whole(name)
}

// sites is each site of a server's file, and that file's text.
func (f serverFolder) sites() (sites []edge.Site, text string, err error) {
	if text, err = f.text(edge.SitesName); err == nil {
		sites, err = edge.ReadSites([]byte(text))
	}
	return sites, text, err
}

// faultOf is err as HQ says it of a server's folder, with the line it is of.
func faultOf(err error) *runtime.CaddyFault {
	if fault, ok := errors.AsType[*edge.Fault](err); ok {
		return new(runtime.CaddyFault(*fault))
	}
	return &runtime.CaddyFault{Said: err.Error()}
}

// servers is each server whose Caddy takes its sites from the repository, as
// its folder holds them, or why its files could not be used. One that keeps
// either file is one, so deleting the other hides no server.
func (f serverFolders) servers() []runtime.CaddyFolder {
	found := []runtime.CaddyFolder{}
	for _, server := range f.Object.Entries {
		files := f.folder(server.Name)
		if files.blobs() == (runtime.CaddyFiles{}) {
			continue
		}
		sites, _, err := files.sites()
		text, unread := files.text(edge.CaddyfileName)
		folder := runtime.CaddyFolder{Server: server.Name, Files: files.blobs(), Snippets: edge.Snippets(text), Sites: mapped(sites, func(site edge.Site) runtime.CaddySite {
			return runtime.CaddySite{Name: site.Name, Snippet: site.Snippet, Upstream: site.Upstream, Note: site.Note}
		})}
		if err = cmp.Or(err, unread); err != nil {
			folder.Fault = faultOf(err)
		}
		found = append(found, folder)
	}
	return found
}

// madeLast is the merge of the change's own that is the last commit to the
// server's file, nil where another is.
func (f front) madeLast() *runtime.CaddyMerge {
	changed, pulls := f.DefaultBranchRef.Target.History.Nodes, f.PullRequests.Nodes
	if len(changed) == 0 || len(pulls) == 0 || pulls[0].MergeCommit.Oid != changed[0].Oid {
		return nil
	}
	return &runtime.CaddyMerge{At: pulls[0].MergedAt, Number: pulls[0].Number, URL: pulls[0].URL, Commit: pulls[0].MergeCommit.Oid}
}

// siteNamed is the site of sites called name, nil where none is.
func siteNamed(sites []edge.Site, name string) *edge.Site {
	if at := slices.IndexFunc(sites, func(site edge.Site) bool { return site.Name == name }); at >= 0 {
		return &sites[at]
	}
	return nil
}

// same is whether two sites have the same lines in a file, or are both none.
func same(one, other *edge.Site) bool {
	if one == nil || other == nil {
		return one == other
	}
	return slices.Equal(one.Lines(), other.Lines())
}

// askedSite is a site of HQ's input as the file would hold it, nil for none.
func askedSite(said *runtime.CaddySite) *edge.Site {
	if said == nil {
		return nil
	}
	return &edge.Site{Name: said.Name, Snippet: said.Snippet, Upstream: said.Upstream, Note: said.Note}
}

// withSite is text with now's lines in place of was's, last where it held
// none and gone where now is nil, and every other line as it was. A comment
// left directly above another site would become that site's note, so an empty
// line keeps it apart.
func withSite(text string, was, now *edge.Site) string {
	var before, after []string
	if text != "" {
		before = strings.Split(strings.TrimSuffix(text, "\n"), "\n")
	}
	if was != nil {
		before, after = before[:was.Line-len(was.Lines())], before[was.Line:]
	}
	if now != nil {
		after = slices.Concat(now.Lines(), after)
	}
	if len(before) > 0 && len(after) > 0 && strings.HasPrefix(before[len(before)-1], "#") && strings.HasPrefix(after[0], "import ") {
		after = slices.Insert(after, 0, "")
	}
	if len(before)+len(after) == 0 {
		return ""
	}
	return strings.Join(slices.Concat(before, after), "\n") + "\n"
}

// publishing is one publish as it goes.
type publishing struct {
	g *githubRepository
	// server names the machine's folder, and through is the connection to it.
	server, through, name string
	status                runtime.CaddyRouteStatus
}

func refusedPublish(format string, args ...any) error {
	return &ProviderError{Message: fmt.Sprintf(format, args...)}
}

// caddyPublish puts or removes one site's line and has its server serve the
// result, or has the server serve what the default branch holds already.
// Asked again after an answer was lost, it goes on from what git holds.
func (r *Registry) caddyPublish(ctx context.Context, spec runtime.CaddyRouteSpec, _ Object) (Result, error) {
	asked, err := runtime.PublishFrom(ctx)
	if err != nil {
		return Result{}, err
	}
	if asked == nil {
		return Result{}, &ProviderError{Message: "nothing was asked to be published"}
	}
	p := &publishing{server: asked.Server, through: spec.ConnectionRef}
	changed, message, err := p.run(ctx, r, *asked)
	if err != nil {
		// Whatever stopped it, the steps it reached are told.
		failed := ProviderError{Err: err}
		if said, ok := errors.AsType[*ProviderError](err); ok {
			failed = *said
		}
		failed.Status = p.status
		return Result{}, &failed
	}
	return Result{Changed: changed, Status: p.status, Message: message}, nil
}

func (p *publishing) run(ctx context.Context, r *Registry, asked runtime.PublishInput) (bool, string, error) {
	if !(&githubRepository{r: r, name: asked.Repository}).optedIn() {
		return false, "", refusedPublish("HQ's update plan does not name %s.", asked.Repository)
	}
	g, err := r.githubInstalledOn(ctx, asked.Repository)
	if err != nil {
		return false, "", err
	}
	p.g = g
	was, now := askedSite(asked.Was), askedSite(asked.Now)
	site := cmp.Or(now, was)
	if site == nil {
		answer, err := p.serve(ctx, asked, "")
		return answer.Changed, p.stands(answer), err
	}
	p.name = site.Name
	for _, each := range []*edge.Site{was, now} {
		if each != nil && !each.Holds() {
			return false, "", refusedPublish("%q is not a site %s takes.", strings.Join(each.Lines(), "\n"), sitesFile(p.server))
		}
	}
	verb, title := "put", "Serve "+p.name+" on "+p.server
	switch {
	case now == nil:
		verb, title = "remove", "Stop serving "+p.name+" on "+p.server
	case was != nil && was.Name != now.Name:
		title = "Serve " + now.Name + " on " + p.server + " in place of " + was.Name
	}
	if err := g.writesAs(ctx, githubMergeWrite); err != nil {
		return false, "", err
	}
	merged, at, err := p.land(ctx, verb, title, "", was, now)
	if err != nil {
		return false, "", err
	}
	p.status.Merged = merged
	runtime.Reached(ctx, p.status)
	answer, err := p.serve(ctx, asked, at)
	if err != nil {
		if merged != nil && answer.Outcome == edge.SitesRefused {
			err = p.putBack(ctx, merged.Commit, title, now, was, err)
		}
		return false, "", err
	}
	return answer.Changed || merged != nil, p.stands(answer), nil
}

// stands is how the server stands once it answered.
func (p *publishing) stands(answer edge.SitesAnswer) string {
	if p.status.WaitsFor != "" {
		return p.server + "'s Caddyfile changed. It loads once it is approved in HQ."
	}
	return p.server + " serves " + short(answer.Commit, 7) + "."
}

// land has the default branch hold the site as now where it holds it as was,
// through a pull request of one commit merged once its checks pass, and is the
// commit that then holds it. Where the branch holds it as now already it writes
// nothing, and answers the commit, and the merge that put it there when that is
// this change's own. A branch that moved under it is read again, once.
func (p *publishing) land(ctx context.Context, verb, title, body string, was, now *edge.Site) (merged *runtime.CaddyMerge, at string, err error) {
	g, path := p.g, sitesFile(p.server)
	branch := sitesBranch + p.server + "/" + verb + "/" + p.name
	for again := false; ; again = true {
		held, err := p.front(ctx, branch)
		if err != nil {
			return nil, "", err
		}
		text, err := p.edited(held, was, now)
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
		commit, err := g.committed(ctx, branch, base.Target.Oid, path, []byte(*text), title, body)
		if err != nil {
			return nil, "", err
		}
		pull, err := json201(g.create(ctx, branch, base.Name, title, body))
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
		made, moved, err := p.merged(ctx, number, commit, base.Target.Oid)
		if moved && !again {
			continue
		}
		if err != nil {
			return nil, "", p.closed(ctx, number, branch, err)
		}
		// The next change from it starts it again, so one left behind costs nothing.
		_, _ = g.api.GitDeleteRefWithResponse(ctx, g.owner, g.repo, "heads/"+branch)
		return &runtime.CaddyMerge{At: stamp(g.r.Now()), Number: number, URL: address, Commit: made}, made, nil
	}
}

// merged merges the pull request at head, asked again while GitHub answers that
// it cannot be merged yet (405), for as long as a check of it takes. GitHub's
// own answer for the pull request says what became of it, a merge whose answer
// was lost included, and a check that failed ends it by its name. moved is a
// head that is not the pull request's (409), or a base that has moved.
func (p *publishing) merged(ctx context.Context, number int, head, base string) (made string, moved bool, err error) {
	for ends := time.Now().Add(mergeWait); ; {
		made, err = p.g.squashed(ctx, number, head)
		status := httpStatus(err)
		if err == nil || status == http.StatusConflict {
			return made, err != nil, err
		}
		lost := status == 0 || status >= http.StatusInternalServerError
		if status != http.StatusMethodNotAllowed && !lost {
			return "", false, err
		}
		now, unread := queried[githubMerging](ctx, p.g, githubPullStatesRead, githubMergeQuery, map[string]any{"number": number}, "merge")
		if unread == nil {
			pull := now.PullRequest
			if pull.Merged {
				return pull.MergeCommit.Oid, false, nil
			}
			if now.DefaultBranchRef.Target.Oid != base {
				return "", true, refusedPublish("The branch #%d goes into moved twice: %v", number, err)
			}
			checks, _ := pull.StatusCheckRollup.checks(head)
			if failing := checksFailing(checks); len(failing) > 0 {
				return "", false, refusedPublish("#%d fails its check: %s.", number, strings.Join(failing, ", "))
			}
		}
		if lost {
			return "", false, err
		}
		if !time.Now().Before(ends) {
			return "", false, refusedPublish("GitHub did not merge #%d in %s: %v", number, mergeWait, err)
		}
		if err := clock.Sleep(ctx, 2*time.Second); err != nil {
			return "", false, err
		}
	}
}

// closed is refusal, with the pull request it gives up on closed, so nothing
// merges it later, though what asked for it has run out of time.
func (p *publishing) closed(ctx context.Context, number int, branch string, refusal error) error {
	g := p.g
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

func (p *publishing) front(ctx context.Context, branch string) (front, error) {
	now, err := queried[front](ctx, p.g, githubMergeWrite, frontQuery, map[string]any{"path": sitesFile(p.server), "branch": branch}, "server's sites")
	if err == nil && (now.DefaultBranchRef.Name == "" || now.DefaultBranchRef.Target.Oid == "") {
		err = &ProviderError{Message: "GitHub named no default branch of " + p.g.name}
	}
	return now, err
}

// edited is the server's file with the site as now in place of was, or nil
// where it holds that already. A site git holds another way, or one that has
// the name was is to take, is someone's change whoever asked has not seen.
func (p *publishing) edited(held front, was, now *edge.Site) (*string, error) {
	files := held.DefaultBranchRef.Target.File
	sites, text, err := files.folder(p.server).sites()
	if err != nil {
		return nil, refusedPublish("%s could not be read: %v.", sitesFile(p.server), err)
	}
	named := func(site *edge.Site) *edge.Site {
		if site == nil {
			return nil
		}
		return siteNamed(sites, site.Name)
	}
	stands, taken := named(cmp.Or(was, now)), named(now)
	renames := was != nil && now != nil && was.Name != now.Name
	if same(taken, now) && (now != nil && !renames || stands == nil) {
		return nil, nil
	}
	if renames && taken != nil {
		return nil, refusedPublish("%s is on %s already.", now.Name, p.server)
	}
	if !same(stands, was) {
		return nil, refusedPublish("%s holds %s another way than this change replaces. Look at it again, then ask for the change once more.", sitesFile(p.server), cmp.Or(was, now).Name)
	}
	for _, server := range files.Object.Entries {
		other := files.folder(server.Name)
		if _, keeps := other[edge.SitesName]; !keeps || server.Name == p.server || now == nil {
			continue
		}
		others, _, err := other.sites()
		if err != nil {
			return nil, refusedPublish("%s could already hold %s: %v.", sitesFile(server.Name), now.Name, err)
		}
		if siteNamed(others, now.Name) != nil {
			return nil, refusedPublish("%s is on %s already.", now.Name, server.Name)
		}
	}
	return new(withSite(text, stands, now)), nil
}

// serve has the server bring itself to the default branch and is its answer.
// at is the commit it must have read, "" for whichever it finds: GitHub may
// answer it with one older, or the branch may have moved on since.
func (p *publishing) serve(ctx context.Context, asked runtime.PublishInput, at string) (edge.SitesAnswer, error) {
	var files serverFolder
	var answer edge.SitesAnswer
	token, err := p.g.tokenFor(ctx, githubContentsRead)
	if err != nil {
		return answer, err
	}
	wants := edge.SitesRequest{Token: secret.New(token), Approved: asked.Approved}
	if asked.Now != nil {
		wants.Must = asked.Now.Name
	}
	request, err := jsonv2.Marshal(wants, secret.Revealing)
	if err != nil {
		return answer, err
	}
	for tries := 1; ; tries++ {
		now, err := p.front(ctx, sitesBranch)
		if err != nil {
			return answer, err
		}
		files = now.DefaultBranchRef.Target.File.folder(p.server)
		p.status.Judged = new(files.blobs())
		said, err := p.g.r.Commands.SSH(ctx, p.through, edge.OperationSitesApply, request)
		if err != nil {
			return answer, err
		}
		answer = edge.SitesAnswer{}
		if err := json.Unmarshal(said, &answer); err != nil {
			return answer, &ProviderError{Message: p.server + "'s answer did not decode", Err: err}
		}
		if answer.Fault == nil {
			answer.Fault = &edge.Fault{Said: "it did not say why"}
		}
		if answer.Outcome == edge.SitesFailed {
			return answer, refusedPublish("%s did not load it: %s", p.server, answer.Fault.Said)
		}
		head := now.DefaultBranchRef.Target.Oid
		if answer.Commit == head && (at == "" || at == head || tries > 1) {
			break
		}
		if tries == 3 {
			return answer, &ProviderError{Message: p.server + " read " + short(answer.Commit, 7) + " as the default branch, not " + short(head, 7)}
		}
		if err := clock.Sleep(ctx, 2*time.Second); err != nil {
			return answer, err
		}
	}
	if answer.AnsweredAt != "" {
		p.status.Answered = &runtime.CaddyAnswered{At: answer.AnsweredAt, Sites: mapped(answer.Sites, func(site edge.SiteAnswer) runtime.CaddySiteAnswer {
			return runtime.CaddySiteAnswer{Name: site.Name, Answers: site.Answers, Untrusted: site.Untrusted}
		})}
	}
	if answer.Outcome == edge.SitesRefused {
		p.status.Refused = faultOf(answer.Fault)
		return answer, refusedPublish("%s refused %s: %s.", p.server, short(answer.Commit, 7), answer.Fault.Said)
	}
	if runtime.CaddyFiles(answer.Judged) != *p.status.Judged {
		return answer, refusedPublish("%s does not serve %s: the folder its own file names is another.", p.server, sitesFile(p.server))
	}
	if answer.Outcome == edge.SitesWait {
		// What an approval is given to is read before anything waits for one.
		if p.status.Changes, err = p.changes(ctx, files, answer.Stood); err == nil {
			p.status.WaitsFor = answer.Judged.Caddyfile
		}
		return answer, err
	}
	p.status.Applied = &runtime.CaddyApplied{At: answer.ServedAt}
	return answer, nil
}

// changes is the text of the server's files as it holds them, by what git
// names those, and as git holds them now.
func (p *publishing) changes(ctx context.Context, files serverFolder, stood edge.Files) (*runtime.CaddyFilesChange, error) {
	found := &runtime.CaddyFilesChange{}
	var err, unread error
	found.Now.Caddyfile, err = files.text(edge.CaddyfileName)
	found.Now.Sites, unread = files.text(edge.SitesName)
	if err = cmp.Or(err, unread); err != nil || stood.Caddyfile == "" || stood.Sites == "" {
		return found, err
	}
	was, err := queried[struct {
		Caddyfile githubBlob `json:"caddyfile"`
		Sites     githubBlob `json:"sites"`
	}](ctx, p.g, githubContentsRead, frontStoodQuery, map[string]any{"caddyfile": stood.Caddyfile, "sites": stood.Sites}, "files the server holds")
	if err == nil && was.Caddyfile.Text != nil && was.Sites.Text != nil {
		found.Was = &runtime.CaddyFiles{Caddyfile: *was.Caddyfile.Text, Sites: *was.Sites.Text}
	}
	return found, err
}

// putBack undoes in git the change merged as commit, which the server refused,
// by landing the site as it was before it. A file changed since is left alone:
// the server's refusal may be of that change.
func (p *publishing) putBack(ctx context.Context, commit, title string, now, was *edge.Site, refusal error) error {
	runtime.Reached(ctx, p.status)
	var merged *runtime.CaddyMerge
	held, err := p.front(ctx, sitesBranch)
	if err == nil {
		if last := held.DefaultBranchRef.Target.History.Nodes; len(last) == 0 || last[0].Oid != commit {
			err = &ProviderError{Message: sitesFile(p.server) + " changed again since"}
		} else {
			merged, _, err = p.land(ctx, putBackVerb, "Put back: "+title, refusal.Error(), now, was)
		}
	}
	if err != nil {
		return &ProviderError{Message: refusal.Error() + " The change is still in git.", Err: err}
	}
	if merged == nil {
		return &ProviderError{Message: refusal.Error() + " The change was in git no longer."}
	}
	p.status.PutBack = merged
	return &ProviderError{Message: fmt.Sprintf("%v It was put back in git as #%d.", refusal, merged.Number)}
}
