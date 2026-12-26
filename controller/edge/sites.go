package edge

import (
	"bytes"
	"cmp"
	"context"
	"crypto/tls"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os/exec"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/ownfile"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// The two files of a server's folder: the reviewed text, and the lines of
// sites it imports by this name.
const (
	caddyfileName = "Caddyfile"
	SitesName     = "sites.caddy"
)

// What bounds sites:apply, well inside the three minutes the controller gives
// a command: the whole run, the wait for another one, and one request to
// GitHub or to a site. Putting files back has a time of its own (backLimit).
const (
	sitesLimit  = 90 * time.Second
	lockWait    = 30 * time.Second
	githubLimit = 15 * time.Second
	siteTry     = 3 * time.Second
	sitePause   = 250 * time.Millisecond
)

const (
	githubAPI        = "https://api.github.com"
	githubAPIVersion = "2022-11-28"
	// maxAnswer bounds one answer of GitHub's, which tells a commit with one
	// file's patch.
	maxAnswer = 4 << 20
)

// SitesRequest is what sites:apply reads on standard input.
type SitesRequest struct {
	// Token reads the contents of the machine's one repository.
	Token secret.Value `json:"token"`
	// Approved is the commit whose Caddyfile a person approved.
	Approved string `json:"approved,omitempty"`
}

// How a sites:apply ended.
const (
	// SitesApplied is that the server stands at the commit, whether this run
	// or an earlier one brought it there.
	SitesApplied = "applied"
	// SitesWait is that the commit's Caddyfile differs from the installed one
	// and the request does not approve that commit. Nothing changed.
	SitesWait = "waits_for_approval"
	// SitesRefused is that the server stands as it did before.
	SitesRefused = "refused"
)

// SitesAnswer is what sites:apply prints.
type SitesAnswer struct {
	// Commit is what the default branch holds, the one judged.
	Commit  string `json:"commit"`
	Outcome string `json:"outcome"`
	// Reason is why it was refused or waits.
	Reason string `json:"reason,omitempty"`
	// Changed is whether this run is what brought the server to the commit.
	Changed bool `json:"changed,omitempty"`
	// ServedAt is when Caddy loaded the commit's files, and AnsweredAt when
	// every site had been asked; each absent where the run did not get there.
	ServedAt   string `json:"served_at,omitempty"`
	AnsweredAt string `json:"answered_at,omitempty"`
	// Sites is each site of the commit as Caddy answered for it while it ran
	// that commit, and empty where Caddy never did.
	Sites []SiteAnswer `json:"sites"`
}

// SiteAnswer is whether a site's own service answered through Caddy.
type SiteAnswer struct {
	Name    string `json:"name"`
	Answers bool   `json:"answers"`
}

// ruling is an outcome other than applied. Any other error is a run that
// reached none.
type ruling struct{ outcome, reason string }

func (r *ruling) Error() string { return r.reason }

func refusal(format string, args ...any) error {
	return &ruling{SitesRefused, fmt.Sprintf(format, args...)}
}

// Site is one site of a sites.caddy, and its line.
type Site struct{ Name, Line string }

// siteLine is every line a sites.caddy may hold: a comment, a site or nothing.
// A comment's characters end at z, short of the brace, since Caddy replaces
// {$VAR} before it knows a comment. An upstream is a name and a port, so no
// line reaches a Unix socket, another scheme or a path.
var siteLine = regexp.MustCompile(`^(#[\x20-\x7a]*|import [a-z_]+ [a-z0-9-]+(\.[a-z0-9-]+)+ ([a-z0-9-]+:)?[1-9][0-9]{1,4})?$`)

// ReadSites is every site of a sites.caddy in its order, or why the whole file
// is refused.
func ReadSites(text []byte) ([]Site, error) {
	sites, named, number := []Site{}, map[string]int{}, 0
	for line := range strings.SplitSeq(string(text), "\n") {
		number++
		if !siteLine.MatchString(line) {
			return nil, fmt.Errorf("line %d of %s is not a site, a comment or empty", number, SitesName)
		}
		if line == "" || line[0] == '#' {
			continue
		}
		name := strings.Fields(line)[2]
		if first := named[name]; first != 0 {
			return nil, fmt.Errorf("line %d of %s names %s, which line %d names", number, SitesName, name, first)
		}
		named[name] = number
		sites = append(sites, Site{name, line})
	}
	return sites, nil
}

// source is where this machine's Caddy files are kept, as its administrator
// wrote it down.
type source struct {
	Repository string `json:"repository"`
	Folder     string `json:"folder"`
}

var (
	repositoryShape = api.MustPattern("Repository")
	folderShape     = regexp.MustCompile(`^[a-z0-9-]+(/[a-z0-9-]+)*$`)
	commitShape     = regexp.MustCompile(`^[0-9a-f]{40}$`)
	tokenShape      = regexp.MustCompile(`^[\x21-\x7e]{1,512}$`)
)

func (r Receiver) source() (source, error) {
	var from source
	data, err := ownfile.Read(r.SourceFile, r.UID, 0o022, MaxBody)
	if err != nil {
		return from, refuse("This machine names no repository for its Caddy files (%s): %v.", r.SourceFile, err)
	}
	if jsonv2.Unmarshal(data, &from, jsonv2.RejectUnknownMembers(true)) != nil ||
		!repositoryShape.MatchString(from.Repository) || !folderShape.MatchString(from.Folder) {
		return from, refuse("%s does not name one repository and one folder.", r.SourceFile)
	}
	return from, nil
}

// github is GitHub's answer to one read.
func (r Receiver) github(ctx context.Context, token secret.Value, path, accept string) ([]byte, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, githubAPI+path, http.NoBody)
	if err != nil {
		return nil, err
	}
	request.Header.Set("Authorization", "Bearer "+token.Reveal())
	request.Header.Set("Accept", accept)
	request.Header.Set("X-GitHub-Api-Version", githubAPIVersion)
	request.Header.Set("User-Agent", "severino-hq-edge")
	client := http.Client{Transport: r.GitHub, Timeout: githubLimit, CheckRedirect: notFollowed}
	answer, err := client.Do(request)
	if err != nil {
		return nil, fmt.Errorf("GitHub did not answer: %w", err)
	}
	defer answer.Body.Close()
	if answer.StatusCode != http.StatusOK {
		return nil, refuse("GitHub answered %d for %s.", answer.StatusCode, path)
	}
	return bounded.Read(answer.Body, maxAnswer, refuse("GitHub's answer for %s is larger than %d bytes.", path, maxAnswer))
}

// notFollowed leaves a redirect as the answer: from GitHub it names another
// repository, and from a site it is the site answering.
func notFollowed(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

// githubCommit is the part of a commit (GitHub's "Get a commit") that is read.
type githubCommit struct {
	SHA    string `json:"sha"`
	Commit struct {
		Verification struct {
			Verified bool   `json:"verified"`
			Reason   string `json:"reason"`
		} `json:"verification"`
	} `json:"commit"`
}

// head is the commit the repository's default branch holds now.
func (r Receiver) head(ctx context.Context, token secret.Value, repository string) (githubCommit, error) {
	const accept = "application/vnd.github+json"
	var tip githubCommit
	var home struct {
		DefaultBranch string `json:"default_branch"`
	}
	data, err := r.github(ctx, token, repository, accept)
	if err != nil {
		return tip, err
	}
	if json.Unmarshal(data, &home) != nil || home.DefaultBranch == "" {
		return tip, refuse("GitHub named no default branch.")
	}
	data, err = r.github(ctx, token, repository+"/commits/heads/"+url.PathEscape(home.DefaultBranch)+"?per_page=1", accept)
	if err != nil {
		return tip, err
	}
	if json.Unmarshal(data, &tip) != nil || !commitShape.MatchString(tip.SHA) {
		return tip, refuse("GitHub named no commit.")
	}
	return tip, nil
}

// applySites brings this server to what git holds and prints how that ended.
// An exit other than 0 reached no ruling: the machine, GitHub or docker failed
// the run, and stderr says how.
func (r Receiver) applySites(ctx context.Context, stdin io.Reader, stdout io.Writer) error {
	body, err := readBody(stdin)
	if err != nil {
		return err
	}
	var asked SitesRequest
	if jsonv2.Unmarshal(body, &asked, jsonv2.RejectUnknownMembers(true)) != nil ||
		!asked.Token.Holds(tokenShape.MatchString) || asked.Approved != "" && !commitShape.MatchString(asked.Approved) {
		// The decoder's error quotes its input, which holds the token.
		return refuse("Refusing: the request is not a token and, where one is approved, its commit.")
	}
	from, err := r.source()
	if err != nil {
		return err
	}
	ctx, stop := context.WithTimeout(ctx, sitesLimit)
	defer stop()
	// Taken before GitHub is asked, so a run that read an older commit never
	// installs it over a newer one.
	release, err := flock.Lock{Path: r.LockFile, Wait: lockWait}.Exclusive(ctx)
	if err != nil {
		return err
	}
	defer release()

	answer := SitesAnswer{Outcome: SitesApplied, Sites: []SiteAnswer{}}
	if err := r.toHead(ctx, asked, from, &answer); err != nil {
		ruled, ok := errors.AsType[*ruling](err)
		if !ok {
			return err
		}
		answer.Outcome, answer.Reason = ruled.outcome, ruled.reason
	}
	return json.NewEncoder(stdout).Encode(answer)
}

// pair is a server's two files.
type pair struct{ caddyfile, sites []byte }

func (r Receiver) files(p pair) []installation {
	return []installation{r.file(r.Caddyfile, p.caddyfile), r.file(r.SitesFile, p.sites)}
}

// toHead judges the default branch's commit, and loads it where it differs
// from what is installed.
func (r Receiver) toHead(ctx context.Context, asked SitesRequest, from source, answer *SitesAnswer) error {
	repository := "/repos/" + from.Repository
	tip, err := r.head(ctx, asked.Token, repository)
	if err != nil {
		return err
	}
	answer.Commit = tip.SHA
	if verification := tip.Commit.Verification; !verification.Verified {
		return refusal("GitHub does not verify the commit's signature (%s)", verification.Reason)
	}
	var next, stood pair
	for _, file := range []struct {
		name, installed string
		next, stood     *[]byte
	}{
		{caddyfileName, r.Caddyfile, &next.caddyfile, &stood.caddyfile},
		{SitesName, r.SitesFile, &next.sites, &stood.sites},
	} {
		path := repository + "/contents/" + from.Folder + "/" + file.name + "?ref=" + tip.SHA
		if *file.next, err = r.github(ctx, asked.Token, path, "application/vnd.github.raw+json"); err != nil {
			return err
		}
		if *file.stood, err = standing(file.installed); err != nil {
			return err
		}
	}
	sites, err := ReadSites(next.sites)
	if err != nil {
		return refusal("%v", err)
	}
	reviewed := bytes.Equal(next.caddyfile, stood.caddyfile)
	if !reviewed && asked.Approved != tip.SHA {
		return &ruling{SitesWait, fmt.Sprintf("%s/%s changed and waits for approval", from.Folder, caddyfileName)}
	}
	door, err := r.door(ctx)
	if err != nil {
		return err
	}
	if !reviewed || !bytes.Equal(next.sites, stood.sites) {
		return r.load(ctx, door, stood, next, sites, answer)
	}
	// A run stopped between its install and its reload left Caddy without
	// these files. Caddy does nothing for the config it already runs.
	if _, err := r.caddy(ctx, "reload", "--config", caddyfile); err != nil {
		return err
	}
	r.answers(ctx, door, sites, nil, answer)
	return nil
}

// load puts next in place of stood, and stood back where Caddy refuses next, a
// site that answered stops, or a line that is new never does.
func (r Receiver) load(ctx context.Context, door *http.Client, stood, next pair, sites []Site, answer *SitesAnswer) error {
	const candidate = candidateDir + "/" + caddyfileName
	if err := r.stage(ctx, io.Discard, io.Discard, tarFile{caddyfileName, next.caddyfile}, tarFile{SitesName, next.sites}); err != nil {
		return fmt.Errorf("the files could not be copied to Caddy's container: %w", err)
	}
	if _, err := r.caddy(ctx, "validate", "--adapter", "caddyfile", "--config", candidate); err != nil {
		return err
	}
	judged, err := r.caddy(ctx, "adapt", "--adapter", "caddyfile", "--config", candidate)
	if err != nil {
		return err
	}
	// An installed Caddyfile that does not adapt is one next may repair.
	running, _ := r.caddy(ctx, "adapt", "--config", caddyfile)

	must, lines := map[string]bool{}, strings.Split(string(stood.sites), "\n")
	for i, before := range r.ask(ctx, door, sites, nil) {
		must[before.Name] = before.Answers || !slices.Contains(lines, sites[i].Line)
	}
	if err := r.put(r.files(next)...); err != nil {
		return errors.Join(err, r.put(r.files(stood)...))
	}
	// Caddy listens for its reload where the config it runs says, which a new
	// Caddyfile may move.
	was, is := adminOf(running), adminOf(judged)
	failed := r.take(ctx, judged, was)
	if failed == nil {
		r.answers(ctx, door, sites, must, answer)
		silent := []string{}
		for _, after := range answer.Sites {
			if must[after.Name] && !after.Answers {
				silent = append(silent, after.Name)
			}
		}
		if len(silent) == 0 {
			answer.Changed = true
			return nil
		}
		failed = refusal("no answer through Caddy from %s", strings.Join(silent, ", "))
	}
	// A reload cut off may have been taken or not, so both addresses are tried:
	// only the one Caddy listens on answers.
	for _, at := range []string{is, was} {
		if err = r.back(ctx, io.Discard, io.Discard, []string{"--address", at}, r.files(stood)...); err == nil {
			return failed
		}
	}
	return refuse("%v. The previous files could not be put back: %v.", failed, err)
}

// take has Caddy load the installed files, once they read inside its container
// as the config that was judged: a container that mounts another file, or a
// Caddyfile that imports another sites.caddy, would reload without complaint
// and serve something else.
func (r Receiver) take(ctx context.Context, judged []byte, at string) error {
	installed, err := r.caddy(ctx, "adapt", "--config", caddyfile)
	if err != nil {
		return err
	}
	if !bytes.Equal(installed, judged) {
		return refusal("Caddy's container does not read the installed files as the ones that were checked")
	}
	_, err = r.caddy(ctx, "reload", "--config", caddyfile, "--address", at)
	return err
}

// adminOf is where a Caddy running config listens for a reload: what the
// config says, or Caddy's own default.
func adminOf(config []byte) string {
	var said struct {
		Admin struct {
			Listen string `json:"listen"`
		} `json:"admin"`
	}
	_ = json.Unmarshal(config, &said)
	return cmp.Or(said.Admin.Listen, "localhost:2019")
}

// caddy is what one of Caddy's own commands prints. One that fails is a
// ruling, worded by the last line it wrote: a log record's message, or the
// line itself.
func (r Receiver) caddy(ctx context.Context, args ...string) ([]byte, error) {
	var said bytes.Buffer
	out, err := r.dockerOutput(ctx, &said, append([]string{"exec", caddyContainer, "caddy"}, args...)...)
	if _, exited := errors.AsType[*exec.ExitError](err); !exited || ctx.Err() != nil {
		return out, cmp.Or(ctx.Err(), err)
	}
	last := bytes.TrimSpace(said.Bytes())
	last = last[bytes.LastIndexByte(last, '\n')+1:]
	var record struct {
		Message string `json:"msg"`
	}
	_ = json.Unmarshal(last, &record)
	return nil, refusal("caddy %s: %s", args[0], cmp.Or(record.Message, string(last)))
}

// door is a client whose every request goes to this machine's Caddy, whatever
// name it asks for: the container's own address, or the machine's loopback
// where the container has none because it uses the machine's network.
func (r Receiver) door(ctx context.Context) (*http.Client, error) {
	var said bytes.Buffer
	out, err := r.dockerOutput(ctx, &said, "inspect", "--format", "{{range .NetworkSettings.Networks}}{{println .IPAddress}}{{end}}", caddyContainer)
	if err != nil {
		return nil, refuse("Caddy's container could not be read: %v: %s", err, strings.TrimSpace(said.String()))
	}
	address := "127.0.0.1"
	for field := range strings.FieldsSeq(string(out)) {
		if ip, err := netip.ParseAddr(field); err == nil {
			address = ip.String()
			break
		}
	}
	return &http.Client{Timeout: siteTry, CheckRedirect: notFollowed, Transport: &http.Transport{
		DisableKeepAlives: true,
		TLSClientConfig:   &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: r.Roots},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, net.JoinHostPort(address, r.Port))
		},
	}}, nil
}

// answers asks every site of the commit Caddy has just loaded, into answer.
func (r Receiver) answers(ctx context.Context, door *http.Client, sites []Site, must map[string]bool, answer *SitesAnswer) {
	answer.ServedAt = r.Now().UTC().Format(time.RFC3339)
	answer.Sites = r.ask(ctx, door, sites, must)
	answer.AnsweredAt = r.Now().UTC().Format(time.RFC3339)
}

// ask asks every site once, at the same time, and asks one that must answer
// again until it does or SiteWait has passed.
func (r Receiver) ask(ctx context.Context, door *http.Client, sites []Site, must map[string]bool) []SiteAnswer {
	ctx, stop := context.WithTimeout(ctx, r.SiteWait)
	defer stop()
	answers := make([]SiteAnswer, len(sites))
	var asking sync.WaitGroup
	for i, site := range sites {
		asking.Go(func() {
			answers[i].Name = site.Name
			answers[i].Answers = answered(ctx, door, site.Name)
			for must[site.Name] && !answers[i].Answers && clock.Sleep(ctx, sitePause) == nil {
				answers[i].Answers = answered(ctx, door, site.Name)
			}
		})
	}
	asking.Wait()
	return answers
}

// answered is whether name's own service answered, with any status. Caddy adds
// "Via: 1.1 Caddy" to a response it forwards (finalizeResponse in its
// reverseproxy.go) and to none it makes itself: its 502, 503 and 504 for a
// service it cannot reach, and its empty 200 for a name it has no site for.
func answered(ctx context.Context, door *http.Client, name string) bool {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://"+name+"/", http.NoBody)
	if err != nil {
		return false
	}
	request.Header.Set("User-Agent", "severino-hq-edge")
	answer, err := door.Do(request)
	if err != nil {
		return false
	}
	_ = answer.Body.Close()
	return slices.ContainsFunc(answer.Header.Values("Via"), func(via string) bool { return strings.HasSuffix(via, " Caddy") })
}
