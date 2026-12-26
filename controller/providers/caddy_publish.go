package providers

import (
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
// committed, merged and served by one action. No check judges it, so what it
// may touch is fixed here, whatever HQ asks:
//
//   - only a repository HQ's update plan names;
//   - only the sites file of a server that has one there (sitesFile);
//   - only the one site its spec names, and the note above it (withSite);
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

// mergeWait is how long GitHub is asked to merge a change it answers 405.
const mergeWait = 30 * time.Second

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
      nodes { number url mergedAt mergeCommit { oid } headRefOid commits(last: 1) { nodes { commit { committedDate } } } }
    }
  }
}`

// frontBeforeQuery asks for a file as a commit held it.
const frontBeforeQuery = `query($owner: String!, $name: String!, $before: String!) {
  repository(owner: $owner, name: $name) { object(expression: $before) { ... on Blob { text isTruncated } } }
}`

// githubBlob is a text file, whose text GitHub leaves out where it is not one.
type githubBlob struct {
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
	// Oid is the folder's git tree, the same whenever what it holds is.
	Oid     string `json:"oid"`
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
			File    frontFolders  `json:"file"`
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
			HeadRefOid string `json:"headRefOid"`
			Commits    struct {
				Nodes []struct {
					Commit struct {
						CommittedDate string `json:"committedDate"`
					} `json:"commit"`
				} `json:"nodes"`
			} `json:"commits"`
		} `json:"nodes"`
	} `json:"pullRequests"`
}

// folder is one server's files.
func (f front) folder(server string) githubEntries[githubBlob] {
	for _, each := range f.DefaultBranchRef.Target.File.Object.Entries {
		if each.Name == server {
			return each.Object
		}
	}
	return githubEntries[githubBlob]{}
}

// sites is each server's file of sites, by the server.
func (f front) sites() (map[string]string, error) {
	held := map[string]string{}
	for _, server := range f.DefaultBranchRef.Target.File.Object.Entries {
		for _, file := range server.Object.Entries {
			if file.Name != edge.SitesName {
				continue
			}
			text, err := file.Object.whole(sitesFile(server.Name))
			if err != nil {
				return nil, err
			}
			held[server.Name] = text
		}
	}
	return held, nil
}

// madeLast is the change's own commit and merge, where that merge is the last
// commit to the server's file.
func (f front) madeLast() (*runtime.CaddyWritten, *runtime.CaddyMerge) {
	changed, pulls := f.DefaultBranchRef.Target.History.Nodes, f.PullRequests.Nodes
	if len(changed) == 0 || len(pulls) == 0 || pulls[0].MergeCommit.Oid != changed[0].Oid || len(pulls[0].Commits.Nodes) == 0 {
		return nil, nil
	}
	pull := pulls[0]
	return &runtime.CaddyWritten{At: pull.Commits.Nodes[0].Commit.CommittedDate, Commit: pull.HeadRefOid},
		&runtime.CaddyMerge{At: pull.MergedAt, Number: pull.Number, URL: pull.URL, Commit: pull.MergeCommit.Oid}
}

// siteOf is a site of a server's file of sites, nil where it holds none of
// that name.
func siteOf(text, name string) (*edge.Site, error) {
	sites, err := edge.ReadSites([]byte(text))
	if at := slices.IndexFunc(sites, func(site edge.Site) bool { return site.Name == name }); at >= 0 {
		return &sites[at], nil
	}
	return nil, err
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

func (p *publishing) refused(why runtime.CaddyPublishRefusal, format string, args ...any) error {
	p.status.Refused = &why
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
	p := &publishing{server: asked.Server, through: spec.ConnectionRef, name: hostname(spec.Domain)}
	changed, message, err := p.run(ctx, r, *asked, spec.Upstream)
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

func (p *publishing) run(ctx context.Context, r *Registry, asked runtime.PublishInput, upstream string) (bool, string, error) {
	if !(&githubRepository{r: r, name: asked.Repository}).optedIn() {
		return false, "", p.refused(runtime.CaddyPublishRefusalNotPlanned, "HQ's update plan does not name %s.", asked.Repository)
	}
	g, err := r.githubInstalledOn(ctx, asked.Repository)
	if _, absent := errors.AsType[notInstalled](err); absent {
		return false, "", p.refused(runtime.CaddyPublishRefusalNotInstalled, "%v", err)
	}
	if err != nil {
		return false, "", err
	}
	p.g = g
	if asked.Change == nil {
		answer, err := p.serve(ctx, asked, "")
		return answer.Changed, p.server + " serves " + short(answer.Commit, 7) + ".", err
	}

	if err := g.writesAs(ctx, githubMergeWrite); err != nil {
		return false, "", err
	}
	var put *edge.Site
	verb, title := string(*asked.Change), "Stop serving "+p.name+" on "+p.server
	if *asked.Change == runtime.CaddyPublishChangePut {
		title = "Serve " + p.name + " on " + p.server
		put = &edge.Site{Name: p.name, Snippet: asked.Snippet, Upstream: upstream, Note: strings.TrimSpace(asked.Note)}
		if !put.Holds() {
			return false, "", p.refused(runtime.CaddyPublishRefusalNotASite, "%q is not a site %s takes.", strings.Join(put.Lines(), "\n"), sitesFile(p.server))
		}
	}
	written, merged, at, err := p.land(ctx, verb, title, "", put)
	if err != nil {
		p.status.Written = written
		return false, "", err
	}
	p.status.Written, p.status.Merged = written, merged
	runtime.Reached(ctx, p.status)
	answer, err := p.serve(ctx, asked, at)
	if err != nil {
		if merged != nil && answer.Outcome == edge.SitesRefused {
			err = p.putBack(ctx, merged.Commit, title, err)
		}
		return false, "", err
	}
	if holds := slices.ContainsFunc(answer.Sites, func(site edge.SiteAnswer) bool { return site.Name == p.name }); holds != (put != nil) {
		return false, "", &ProviderError{Message: p.server + " does not serve " + sitesFile(p.server) + ": the folder its own file names is another"}
	}
	return answer.Changed || merged != nil, title + ": done.", nil
}

// land has the default branch hold the site's lines as put, through a pull
// request of one commit merged at once, and is the commit that then holds
// them. Where the branch holds them already it writes nothing, and answers the
// commit and the merge that put them there when those are this change's own. A
// branch that moved under it is read again, once.
func (p *publishing) land(ctx context.Context, verb, title, body string, put *edge.Site) (written *runtime.CaddyWritten, merged *runtime.CaddyMerge, at string, err error) {
	g, path := p.g, sitesFile(p.server)
	branch := sitesBranch + p.server + "/" + verb + "/" + p.name
	for again := false; ; again = true {
		now, err := p.front(ctx, branch)
		if err != nil {
			return nil, nil, "", err
		}
		text, err := p.edited(now, put)
		if err != nil {
			return nil, nil, "", err
		}
		base := now.DefaultBranchRef
		if text == nil {
			written, merged = now.madeLast()
			return written, merged, base.Target.Oid, nil
		}
		if err := g.branched(ctx, branch, base.Target.Oid); err != nil {
			return nil, nil, "", err
		}
		commit, err := g.committed(ctx, branch, base.Target.Oid, path, []byte(*text), title, body)
		if err != nil {
			return nil, nil, "", err
		}
		written = &runtime.CaddyWritten{At: stamp(g.r.Now()), Commit: commit}
		if verb != putBackVerb {
			runtime.Reached(ctx, runtime.CaddyRouteStatus{Written: written})
		}
		pull, err := json201(g.create(ctx, branch, base.Name, title, body))
		number, address := pull.Number, pull.HTMLURL
		if httpStatus(err) == http.StatusUnprocessableEntity {
			// One is open from the branch already, and now holds this commit.
			var open []githubapi.PullRequestSimple
			if open, err = g.openFrom(ctx, branch); len(open) > 0 {
				number, address = open[0].Number, open[0].HTMLURL
			}
		}
		if err == nil && number == 0 {
			err = &ProviderError{Message: "GitHub opened no pull request from " + branch}
		}
		if err != nil {
			return written, nil, "", err
		}
		made, moved, err := p.merged(ctx, number, commit, base.Target.Oid)
		if moved && !again {
			continue
		}
		if moved {
			err = p.closed(ctx, number, branch, p.refused(runtime.CaddyPublishRefusalMoved, "The branch #%d goes into moved twice: %v", number, err))
		} else if httpStatus(err) == http.StatusMethodNotAllowed {
			err = p.closed(ctx, number, branch, p.refused(runtime.CaddyPublishRefusalNotMerged, "GitHub did not merge #%d in %s: %v", number, mergeWait, err))
		}
		if err != nil {
			return written, nil, "", err
		}
		merged = &runtime.CaddyMerge{At: stamp(g.r.Now()), Number: number, URL: address, Commit: made}
		// The next change from it starts it again, so one left behind costs nothing.
		_, _ = g.api.GitDeleteRefWithResponse(ctx, g.owner, g.repo, "heads/"+branch)
		return written, merged, made, nil
	}
}

// merged merges the pull request at head, asked again while GitHub answers 405
// (merge cannot be performed) and the default branch is still at base. A check
// the branch's rules require is expected until GitHub registers it, skipped or
// not, some seconds after the pull request opens. moved is a head that is not
// the pull request's (409), or a base that has moved.
func (p *publishing) merged(ctx context.Context, number int, head, base string) (made string, moved bool, err error) {
	for ends := time.Now().Add(mergeWait); ; {
		made, err = p.g.squashed(ctx, number, head)
		if status := httpStatus(err); status != http.StatusMethodNotAllowed {
			return made, status == http.StatusConflict, err
		}
		now, unread := p.front(ctx, sitesBranch)
		if unread != nil {
			return "", false, unread
		}
		if now.DefaultBranchRef.Target.Oid != base {
			return "", true, err
		}
		if !time.Now().Before(ends) {
			return "", false, err
		}
		if err := clock.Sleep(ctx, time.Second); err != nil {
			return "", false, err
		}
	}
}

// closed is refusal, with the pull request it leaves unmerged closed, so
// nothing merges it later.
func (p *publishing) closed(ctx context.Context, number int, branch string, refusal error) error {
	g := p.g
	if _, err := json200(g.api.PullsUpdateWithResponse(ctx, g.owner, g.repo, strconv.Itoa(number), githubapi.PullsUpdateJSONRequestBody{State: githubapi.PullsUpdateJSONBodyStateClosed})); err != nil {
		return &ProviderError{Message: fmt.Sprintf("%v Close #%d on GitHub: it is still open.", refusal, number), Err: err}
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

// edited is the server's file with the site's lines as put, or nil where it
// holds them already.
func (p *publishing) edited(now front, put *edge.Site) (*string, error) {
	held, err := now.sites()
	if err != nil {
		return nil, err
	}
	text, kept := held[p.server]
	if !kept {
		return nil, p.refused(runtime.CaddyPublishRefusalNoServer, "%s keeps no %s.", p.g.name, sitesFile(p.server))
	}
	was, err := siteOf(text, p.name)
	if err != nil {
		return nil, p.refused(runtime.CaddyPublishRefusalNotASite, "%s is not a file %s takes: %v.", sitesFile(p.server), p.server, err)
	}
	for server, other := range held {
		if server == p.server || put == nil {
			continue
		}
		taken, err := siteOf(other, p.name)
		if err != nil {
			return nil, p.refused(runtime.CaddyPublishRefusalNotASite, "%s could already hold %s: %v.", sitesFile(server), p.name, err)
		}
		if taken != nil {
			return nil, p.refused(runtime.CaddyPublishRefusalNameTaken, "%s is on %s already.", p.name, server)
		}
	}
	if was == nil && put == nil || was != nil && put != nil && slices.Equal(was.Lines(), put.Lines()) {
		return nil, nil
	}
	return new(withSite(text, was, put)), nil
}

// serve has the server bring itself to the default branch and is its answer.
// at is the commit it must have read, "" for whichever it finds: GitHub may
// answer it with one older, or the branch may have moved on since.
func (p *publishing) serve(ctx context.Context, asked runtime.PublishInput, at string) (edge.SitesAnswer, error) {
	var now front
	var answer edge.SitesAnswer
	token, err := p.g.tokenFor(ctx, githubContentsRead)
	if err != nil {
		return answer, err
	}
	request, err := jsonv2.Marshal(edge.SitesRequest{Token: secret.New(token), Approved: asked.Approved}, secret.Revealing)
	if err != nil {
		return answer, err
	}
	for tries := 1; ; tries++ {
		if now, err = p.front(ctx, sitesBranch); err != nil {
			return answer, err
		}
		said, err := p.g.r.Commands.SSH(ctx, p.through, edge.OperationSitesApply, request)
		if err != nil {
			return answer, err
		}
		answer = edge.SitesAnswer{}
		if err := json.Unmarshal(said, &answer); err != nil || answer.Commit == "" {
			return answer, &ProviderError{Message: p.server + "'s answer did not decode", Err: err}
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
	p.status.Folder = now.folder(p.server).Oid
	if answer.ServedAt != "" {
		p.status.Served = &runtime.CaddyServed{At: answer.ServedAt, Commit: answer.Commit}
	}
	if answer.AnsweredAt != "" {
		p.status.Answered = &runtime.CaddyAnswered{At: answer.AnsweredAt, Sites: mapped(answer.Sites, func(site edge.SiteAnswer) runtime.CaddySiteAnswer {
			return runtime.CaddySiteAnswer{Name: site.Name, Answers: site.Answers}
		})}
	}
	switch answer.Outcome {
	case edge.SitesApplied:
		return answer, nil
	case edge.SitesWait:
		if p.status.Caddyfile, err = p.caddyfile(ctx, now, asked.Served); err != nil {
			return answer, err
		}
		p.status.WaitsFor = answer.Commit
		return answer, p.refused(runtime.CaddyPublishRefusalWaitsForApproval, "%s at %s: %s.", p.server, short(answer.Commit, 7), answer.Reason)
	}
	return answer, p.refused(runtime.CaddyPublishRefusalServer, "%s refused %s: %s.", p.server, short(answer.Commit, 7), answer.Reason)
}

// caddyfile is the server's Caddyfile as it last served it, at the commit
// served, and as now holds it, which is what an approval is given to.
func (p *publishing) caddyfile(ctx context.Context, now front, served string) (*runtime.CaddyfileChange, error) {
	change := &runtime.CaddyfileChange{}
	for _, file := range now.folder(p.server).Entries {
		if file.Name == edge.CaddyfileName {
			text, err := file.Object.whole(edge.CaddyfileName)
			if err != nil {
				return nil, err
			}
			change.Now = text
		}
	}
	if served == "" {
		return change, nil
	}
	was, err := p.before(ctx, served+":"+edge.FrontDoor+"/"+p.server+"/"+edge.CaddyfileName)
	change.Was = was
	return change, err
}

// before is a file's text as an expression of git names it.
func (p *publishing) before(ctx context.Context, named string) (string, error) {
	was, err := queried[struct {
		Object githubBlob `json:"object"`
	}](ctx, p.g, githubContentsRead, frontBeforeQuery, map[string]any{"before": named}, "file before the change")
	if err != nil {
		return "", err
	}
	return was.Object.whole(named)
}

// putBack undoes in git the change merged as commit, which the server
// refused, by landing the site's lines as they were before it. A file changed
// since is left alone: the server's refusal may be of that change.
func (p *publishing) putBack(ctx context.Context, commit, title string, refusal error) error {
	runtime.Reached(ctx, p.status)
	why := p.status.Refused
	merged, err := p.undone(ctx, commit, "Put back: "+title, refusal.Error())
	p.status.Refused = why
	if err != nil {
		return &ProviderError{Message: refusal.Error() + " The change is still in git.", Err: err}
	}
	if merged == nil {
		return &ProviderError{Message: refusal.Error() + " The change was in git no longer."}
	}
	p.status.PutBack = &runtime.CaddyPutBack{At: merged.At, Number: merged.Number, URL: merged.URL, Commit: merged.Commit, Reason: refusal.Error()}
	now, err := p.front(ctx, sitesBranch)
	if err != nil {
		return &ProviderError{Message: fmt.Sprintf("%v It was put back in git as #%d, which HQ could not read.", refusal, merged.Number), Err: err}
	}
	p.status.Folder = now.folder(p.server).Oid
	return &ProviderError{Message: fmt.Sprintf("%v It was put back in git as #%d.", refusal, merged.Number)}
}

func (p *publishing) undone(ctx context.Context, commit, title, why string) (*runtime.CaddyMerge, error) {
	path := sitesFile(p.server)
	now, err := p.front(ctx, sitesBranch)
	if err != nil {
		return nil, err
	}
	if last := now.DefaultBranchRef.Target.History.Nodes; len(last) == 0 || last[0].Oid != commit {
		return nil, &ProviderError{Message: path + " changed again since"}
	}
	text, err := p.before(ctx, commit+"^:"+path)
	if err != nil {
		return nil, err
	}
	was, err := siteOf(text, p.name)
	if err != nil {
		return nil, err
	}
	_, merged, _, err := p.land(ctx, putBackVerb, title, why, was)
	return merged, err
}
