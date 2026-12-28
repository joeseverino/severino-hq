package providers

import (
	"cmp"
	"context"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"slices"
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

// githubContentsRead is what the token handed to a server holds.
var githubContentsRead = githubapi.AppPermissions{Contents: githubapi.AppPermissionsContentsRead}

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

// caddyPublish puts or removes one site's line and has its server serve the
// result, or has the server serve what the default branch holds already.
// Asked again after an answer was lost, it goes on from what git holds.
func (r *Registry) caddyPublish(ctx context.Context, spec runtime.CaddyRouteSpec, _ Object) (Result, error) {
	asked, err := runtime.AskedFrom(ctx, runtime.Pending_Input.AsPublishInput)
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
		return false, "", refusedChange("HQ's update plan does not name %s.", asked.Repository)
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
			return false, "", refusedChange("%q is not a site %s takes.", strings.Join(each.Lines(), "\n"), sitesFile(p.server))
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
	merged, at, err := p.landing(verb, title, asked.Body, was, now).land(ctx)
	if err != nil {
		return false, "", err
	}
	p.status.Merged = merged
	runtime.Reached(ctx, p.status)
	answer, err := p.serve(ctx, asked, at)
	if err != nil {
		if merged != nil && answer.Outcome == edge.SitesRefused {
			err = p.putBack(ctx, merged.Commit, title, asked.Body, now, was, err)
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

// landing is the change of the site from was to now, on a branch named for it.
func (p *publishing) landing(verb, title, body string, was, now *edge.Site) landing {
	branch := sitesBranch + p.server + "/" + verb + "/" + p.name
	return landing{p.g, frontTree, sitesFile(p.server), branch, title, body, func(files serverFolders) (*string, error) {
		return p.edited(files, was, now)
	}}
}

func (p *publishing) front(ctx context.Context) (gitHead, error) {
	return p.g.headOf(ctx, frontTree, sitesFile(p.server), sitesBranch)
}

// edited is the server's file with the site as now in place of was, or nil
// where it holds that already. A site git holds another way, or one that has
// the name was is to take, is someone's change whoever asked has not seen.
func (p *publishing) edited(files serverFolders, was, now *edge.Site) (*string, error) {
	sites, text, err := files.folder(p.server).sites()
	if err != nil {
		return nil, refusedChange("%s could not be read: %v.", sitesFile(p.server), err)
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
		return nil, refusedChange("%s is on %s already.", now.Name, p.server)
	}
	if !same(stands, was) {
		return nil, refusedChange("%s holds %s another way than this change replaces. Look at it again, then ask for the change once more.", sitesFile(p.server), cmp.Or(was, now).Name)
	}
	for _, server := range files.Object.Entries {
		other := files.folder(server.Name)
		if _, keeps := other[edge.SitesName]; !keeps || server.Name == p.server || now == nil {
			continue
		}
		others, _, err := other.sites()
		if err != nil {
			return nil, refusedChange("%s could already hold %s: %v.", sitesFile(server.Name), now.Name, err)
		}
		if siteNamed(others, now.Name) != nil {
			return nil, refusedChange("%s is on %s already.", now.Name, server.Name)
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
		now, err := p.front(ctx)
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
			return answer, refusedChange("%s did not load it: %s", p.server, answer.Fault.Said)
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
		return answer, refusedChange("%s refused %s: %s.", p.server, short(answer.Commit, 7), answer.Fault.Said)
	}
	if runtime.CaddyFiles(answer.Judged) != *p.status.Judged {
		return answer, refusedChange("%s does not serve %s: the folder its own file names is another.", p.server, sitesFile(p.server))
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
// the server's refusal may be of that change. It says what the change it undoes
// said, whose workflow in HQ holds the refusal.
func (p *publishing) putBack(ctx context.Context, commit, title, body string, now, was *edge.Site, refusal error) error {
	runtime.Reached(ctx, p.status)
	var merged *runtime.GitMerge
	held, err := p.front(ctx)
	if err == nil {
		if last := held.DefaultBranchRef.Target.History.Nodes; len(last) == 0 || last[0].Oid != commit {
			err = &ProviderError{Message: sitesFile(p.server) + " changed again since"}
		} else {
			merged, _, err = p.landing(putBackVerb, "Put back: "+title, body, now, was).land(ctx)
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
