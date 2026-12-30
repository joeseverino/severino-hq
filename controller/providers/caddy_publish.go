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
//   - only from a branch under SitesBranch, onto the head it read.
//
// The server reads the repository for itself (edge's sites:apply), so nothing
// this action tells it can put another text there.

// SitesBranch begins every branch a site's change is merged from.
const SitesBranch = "hq/sites/"

// sitesFile is a server's file of sites.
func sitesFile(server string) string { return edge.ReverseProxy + "/" + server + "/" + edge.SitesName }

// caddy is a server's folder, with the shared file of the folder above where
// its Caddyfile imports that.
func (f serverFolders) caddy(server string) serverFolder {
	files := f.folder(server)
	delete(files, edge.SharedName)
	shared, kept := f.files()[edge.SharedName]
	if text := files[edge.CaddyfileName].Text; kept && text != nil && edge.Shares(*text) {
		files[edge.SharedName] = shared
	}
	return files
}

// blobs is what git names each of the files.
func (f serverFolder) blobs() runtime.CaddyFiles {
	return runtime.CaddyFiles{Caddyfile: f[edge.CaddyfileName].Oid, Shared: f[edge.SharedName].Oid, Sites: f[edge.SitesName].Oid}
}

// texts is the text of each file, and why one that has to be there is not.
func (f serverFolder) texts() (texts runtime.CaddyFiles, err error) {
	var unshared error
	var shared []byte
	texts.Caddyfile, err = f.text(edge.CaddyfileName)
	if _, kept := f[edge.SharedName]; kept {
		texts.Shared, unshared = f.text(edge.SharedName)
		shared = []byte(texts.Shared)
	}
	_, missing := edge.Whole(texts.Caddyfile, shared)
	sites, unread := f.text(edge.SitesName)
	texts.Sites = sites
	return texts, cmp.Or(err, unshared, missing, unread)
}

// wholeOf is the whole Caddyfile of a server's texts.
func wholeOf(texts runtime.CaddyFiles) string {
	whole, _ := edge.Whole(texts.Caddyfile, []byte(texts.Shared))
	return whole
}

func (f serverFolder) text(name string) (string, error) {
	file, kept := f[name]
	if !kept {
		return "", &ProviderError{Message: name + " is missing from its folder"}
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
		files := f.caddy(server.Name)
		if files.blobs() == (runtime.CaddyFiles{}) {
			continue
		}
		sites, _, err := files.sites()
		texts, unread := files.texts()
		text := wholeOf(texts)
		folder := runtime.CaddyFolder{Server: server.Name, Files: files.blobs(), Snippets: edge.Snippets(text), Sites: mapped(sites, func(site edge.Site) runtime.CaddySite {
			return runtime.CaddySite{Name: site.Name, Snippet: site.Snippet, Upstream: site.Upstream, Note: site.Note}
		})}
		folder.Certificates = certificateFiles(text, folder.Snippets)
		if err = cmp.Or(err, unread); err != nil {
			folder.Fault = faultOf(err)
		}
		found = append(found, folder)
	}
	return found
}

// certificateFiles is the certificate file each of a Caddyfile's snippets
// names in its tls line, or in that of a snippet it imports, as written there.
// One that names none, as with tls internal, is left out.
func certificateFiles(caddyfile string, snippets []string) map[string]string {
	lines, within := map[string][][]string{}, ""
	for line := range strings.Lines(caddyfile) {
		if name, begins := strings.CutPrefix(line, "("); begins {
			within, _, _ = strings.Cut(name, ")")
		} else if strings.HasPrefix(line, "}") {
			within = ""
		} else if words := strings.Fields(line); within != "" && len(words) > 1 {
			lines[within] = append(lines[within], words)
		}
	}
	found := map[string]string{}
	for _, name := range snippets {
		read := []string{name}
		for at := 0; at < len(read); at++ {
			for _, words := range lines[read[at]] {
				switch {
				case words[0] == "import" && !slices.Contains(read, words[1]):
					read = append(read, words[1])
				case words[0] == "tls" && len(words) > 2 && words[2] != "{" && words[2][0] != '#':
					found[name] = words[1]
				}
			}
		}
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

// withSite is text with now's lines in place of was's, and every other line as
// it was. A new name goes before the first that sorts after it, an empty line
// apart, and one that goes takes its empty line along. A comment left directly
// above another site would become that site's note, so an empty line keeps it
// apart.
func withSite(text string, was, now *edge.Site) string {
	var lines []string
	if text != "" {
		lines = strings.Split(strings.TrimSuffix(text, "\n"), "\n")
	}
	empty := func(at int) bool { return at < 0 || at >= len(lines) || lines[at] == "" }
	at := -1
	if was != nil {
		at = was.Line - len(was.Lines())
		lines = slices.Delete(lines, at, was.Line)
		if now == nil || now.Name != was.Name {
			if len(lines) > 0 && empty(at-1) && empty(at) {
				lines = slices.Delete(lines, max(at-1, 0), max(at, 1))
				at = max(at-1, 0)
			}
			lines = apart(lines, at)
			at = -1
		}
	}
	if now != nil {
		put := now.Lines()
		if at < 0 {
			at = len(lines)
			// What is left reads as it did whole.
			others, _ := edge.ReadSites([]byte(strings.Join(lines, "\n")))
			if next := slices.IndexFunc(others, func(site edge.Site) bool { return site.Name > now.Name }); next >= 0 {
				at = others[next].Line - len(others[next].Lines())
			}
			if !empty(at) {
				put = append(put, "")
			}
			if !empty(at - 1) {
				put = slices.Insert(put, 0, "")
			}
		}
		lines = apart(slices.Insert(lines, at, put...), at)
	}
	if len(lines) == 0 {
		return ""
	}
	return strings.Join(lines, "\n") + "\n"
}

// apart is lines with an empty one before at, where a comment ends there and a
// site begins.
func apart(lines []string, at int) []string {
	if at > 0 && at < len(lines) && strings.HasPrefix(lines[at-1], "#") && strings.HasPrefix(lines[at], "import ") {
		return slices.Insert(lines, at, "")
	}
	return lines
}

// publishing is one publish as it goes.
type publishing struct {
	r   *Registry
	git gitHost
	// server names the machine's folder, and through is the connection to it.
	server, through string
	status          runtime.CaddyRouteStatus
	// named is that the server was asked again with its own name for the change.
	named bool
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
	p := &publishing{r: r, server: asked.Server, through: spec.ConnectionRef}
	changed, message, err := p.run(ctx, *asked)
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

func (p *publishing) run(ctx context.Context, asked runtime.PublishInput) (changed bool, message string, err error) {
	was, now := askedSite(asked.Was), askedSite(asked.Now)
	for _, each := range []*edge.Site{was, now} {
		if each != nil && !each.Holds() {
			return false, "", refusedChange("%q is not a valid site for %s.", strings.Join(each.Lines(), "\n"), sitesFile(p.server))
		}
	}
	if p.git, err = p.r.gitHostOf(ctx, asked.Repository); err != nil {
		return false, "", err
	}
	var title string
	switch {
	case cmp.Or(now, was) == nil:
		if asked.Compares {
			if waits, err := p.compared(ctx); waits || err != nil {
				return false, p.stands(edge.SitesAnswer{}), err
			}
		}
		answer, err := p.serve(ctx, asked, "")
		return answer.Changed, p.stands(answer), err
	case now == nil:
		title = "Stop serving " + was.Name + " on " + p.server
	case was != nil && was.Name != now.Name:
		title = "Serve " + now.Name + " on " + p.server + " in place of " + was.Name
	default:
		title = "Serve " + now.Name + " on " + p.server
	}
	merged, at, err := p.landing(SitesBranch, title, asked.Body, was, now).land(ctx)
	if err != nil {
		return false, "", err
	}
	p.status.Merged = merged
	runtime.Reached(ctx, p.status)
	answer, err := p.serve(ctx, asked, at)
	if err != nil {
		if merged != nil && answer.Outcome == edge.SitesRefused {
			err = p.putBack(ctx, asked, merged.Commit, title, now, was, err)
		}
		return false, "", err
	}
	return answer.Changed || merged != nil, p.stands(answer), nil
}

// stands is how the server stands once it answered.
func (p *publishing) stands(answer edge.SitesAnswer) string {
	if p.status.WaitsFor != "" {
		return p.server + "'s Caddy files changed. They load once they are approved in HQ."
	}
	return p.server + " serves " + short(answer.Commit, 7) + "."
}

// landing is the change of the site from was to now.
func (p *publishing) landing(under, title, body string, was, now *edge.Site) landing {
	return landing{p.r, p.git, edge.ReverseProxy, sitesFile(p.server), under, title, body, func(files serverFolders) (*string, error) {
		return p.edited(files, was, now)
	}}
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
		return nil, refusedChange("%s is already on %s.", now.Name, p.server)
	}
	if !same(stands, was) {
		return nil, refusedChange("%s changed since you opened it. Reload and try again.", cmp.Or(was, now).Name)
	}
	for _, server := range files.Object.Entries {
		other := files.folder(server.Name)
		if _, keeps := other[edge.SitesName]; !keeps || server.Name == p.server || now == nil {
			continue
		}
		others, _, err := other.sites()
		if err != nil {
			return nil, refusedChange("%s may already list %s: %v.", sitesFile(server.Name), now.Name, err)
		}
		if siteNamed(others, now.Name) != nil {
			return nil, refusedChange("%s is already on %s.", now.Name, server.Name)
		}
	}
	return new(withSite(text, stands, now)), nil
}

// serve has the server bring itself to the default branch and is its answer.
// at is the commit it must have read, "" for whichever it finds: the host may
// answer it with one older, or the branch may have moved on since.
func (p *publishing) serve(ctx context.Context, asked runtime.PublishInput, at string) (edge.SitesAnswer, error) {
	var files serverFolder
	var answer edge.SitesAnswer
	token, err := p.git.reading(ctx)
	if err != nil {
		return answer, err
	}
	wants := edge.SitesRequest{Token: token, Approved: asked.Approved}
	if asked.Now != nil {
		wants.Must = asked.Now.Name
	}
	request, err := jsonv2.Marshal(wants, secret.Revealing)
	if err != nil {
		return answer, err
	}
	for tries := 1; ; tries++ {
		now, err := p.git.head(ctx, edge.ReverseProxy, sitesFile(p.server))
		if err != nil {
			return answer, err
		}
		files = now.Files.caddy(p.server)
		p.status.Judged = new(files.blobs())
		said, err := p.r.Commands.SSH(ctx, p.through, edge.OperationSitesApply, request)
		if err != nil {
			return answer, err
		}
		answer = edge.SitesAnswer{}
		if err := json.Unmarshal(said, &answer); err != nil {
			return answer, &ProviderError{Message: p.server + "'s answer did not decode", Err: err}
		}
		if update := outdated(answer.Version, edge.NeededToShare); p.status.Judged.Shared != "" && update != "" {
			return answer, refusedChange("%s cannot load %s yet: %s.", p.server, edge.SharedName, update)
		}
		if answer.Fault == nil {
			answer.Fault = &edge.Fault{Said: "it did not say why"}
		}
		if answer.Outcome == edge.SitesFailed {
			return answer, refusedChange("%s did not load it: %s", p.server, answer.Fault.Said)
		}
		head := now.Commit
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
		asking, done := context.WithTimeout(ctx, 3*time.Second)
		defer done()
		p.status.Answered = &runtime.CaddyAnswered{At: answer.AnsweredAt, Sites: mapped(answer.Sites, func(site edge.SiteAnswer) runtime.CaddySiteAnswer {
			said := runtime.CaddySiteAnswer{Name: site.Name, Answers: site.Answers, Untrusted: site.Untrusted}
			if at := p.r.anAddress(asking, site.Name); at != site.Name {
				said.Address = at
			}
			return said
		})}
	}
	if answer.Outcome == edge.SitesRefused {
		p.status.Refused = faultOf(answer.Fault)
		return answer, refusedChange("%s rejected %s: %s.", p.server, short(answer.Commit, 7), answer.Fault.Said)
	}
	if runtime.CaddyFiles(answer.Judged) != *p.status.Judged {
		return answer, refusedChange("%s does not serve %s: its own config names another folder.", p.server, sitesFile(p.server))
	}
	if answer.Outcome == edge.SitesWait {
		// What an approval is given to is read before anything waits for one.
		changes, err := p.changes(ctx, files, answer.Stood)
		if err != nil {
			return answer, err
		}
		if !p.named && answer.Judged.Reviewed() == answer.Stood.Reviewed() && ownLoss(asked, changes) {
			p.named, asked.Approved = true, answer.WaitsFor
			return p.serve(ctx, asked, at)
		}
		p.status.Changes, p.status.WaitsFor = changes, cmp.Or(answer.WaitsFor, answer.Judged.Caddyfile)
		return answer, nil
	}
	p.status.Applied = &runtime.CaddyApplied{At: answer.ServedAt}
	return answer, nil
}

// ownLoss is whether all that changes takes from the server's sites is the
// change asked for, which whoever asked approved: the server holds the site as
// they saw it, and beside that change nothing else is lost.
func ownLoss(asked runtime.PublishInput, changes *runtime.CaddyFilesChange) bool {
	was, now := askedSite(asked.Was), askedSite(asked.Now)
	if changes.Was == nil || cmp.Or(was, now) == nil {
		return false
	}
	sites, err := edge.ReadSites([]byte(changes.Was.Sites))
	stands := siteNamed(sites, cmp.Or(was, now).Name)
	if err != nil || (stands == nil) != (was == nil) || was != nil && stands.String() != was.String() {
		return false
	}
	return len(edge.Loses(wholeOf(*changes.Was), withSite(changes.Was.Sites, stands, now), changes.Now.Sites)) == 0
}

// compared is whether the server's files differ from git's, told as a load that
// waits for approval: the setup their commit brings is applied first, and the
// approval of that is of them too. It has the server load nothing.
func (p *publishing) compared(ctx context.Context) (bool, error) {
	config, err := p.r.caddyConfig(ctx, p.through)
	if err != nil {
		return false, err
	}
	now, err := p.git.head(ctx, edge.ReverseProxy, sitesFile(p.server))
	if err != nil {
		return false, err
	}
	files := now.Files.caddy(p.server)
	judged := files.blobs()
	if config.Installed == nil || *config.Installed == judged {
		return false, nil
	}
	changes, err := p.changes(ctx, files, edge.Files(*config.Installed))
	if err != nil {
		return false, err
	}
	p.status.Judged, p.status.Changes, p.status.WaitsFor = &judged, changes, judged.Caddyfile
	if changes.Was != nil && outdated(config.Version, edge.NeededToWeigh) == "" {
		p.status.WaitsFor = edge.Approval(edge.Files(judged), edge.Loses(wholeOf(*changes.Was), changes.Was.Sites, changes.Now.Sites))
	}
	return true, nil
}

// changes is the text of the server's files as it holds them, by what git
// names those, and as git holds them now.
func (p *publishing) changes(ctx context.Context, files serverFolder, stood edge.Files) (*runtime.CaddyFilesChange, error) {
	texts, err := files.texts()
	found := &runtime.CaddyFilesChange{Now: texts}
	if err != nil || stood.Caddyfile == "" || stood.Sites == "" {
		return found, err
	}
	blobs := []string{stood.Caddyfile, stood.Sites}
	if stood.Shared != "" {
		blobs = append(blobs, stood.Shared)
	}
	was, err := p.git.texts(ctx, blobs...)
	if !slices.ContainsFunc(blobs, func(blob string) bool { _, held := was[blob]; return !held }) {
		found.Was = &runtime.CaddyFiles{Caddyfile: was[stood.Caddyfile], Shared: was[stood.Shared], Sites: was[stood.Sites]}
	}
	return found, err
}

// putBack undoes in git the change merged as commit, which the server refused,
// by landing the site as it was before it. A file changed since is left alone:
// the server's refusal may be of that change. It says what the change it undoes
// said, whose workflow in HQ holds the refusal. Nobody asked for it, so HQ's App
// merges it whoever merged the change.
func (p *publishing) putBack(ctx context.Context, asked runtime.PublishInput, commit, title string, now, was *edge.Site, refusal error) error {
	runtime.Reached(ctx, p.status)
	var merged *runtime.GitMerge
	var held gitHead
	git, err := p.r.gitHostOf(runtime.AsApp(ctx), asked.Repository)
	if err == nil {
		p.git = git
		held, err = git.head(ctx, edge.ReverseProxy, sitesFile(p.server))
	}
	if err == nil {
		if held.Changed != commit {
			err = &ProviderError{Message: sitesFile(p.server) + " changed again since"}
		} else {
			merged, _, err = p.landing(SitesBranch+"back/", "Put back: "+title, asked.Body, now, was).land(ctx)
		}
	}
	if err != nil {
		return &ProviderError{Message: refusal.Error() + " The change is still in git.", Err: err}
	}
	if merged == nil {
		return &ProviderError{Message: refusal.Error() + " The change is no longer in git."}
	}
	p.status.PutBack = merged
	return &ProviderError{Message: fmt.Sprintf("%v Reverted in git as #%d.", refusal, merged.Number)}
}
