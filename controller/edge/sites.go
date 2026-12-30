package edge

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha1" //nolint:gosec // G505: git names an object by its SHA-1
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	jsonv2 "encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/ownfile"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// The two files of a server's folder: the reviewed text, and the lines of
// sites it imports by this name. SharedName is a third it may import, reviewed
// too, from the folder above: one for every server that does.
const (
	CaddyfileName = "Caddyfile"
	SitesName     = "sites.caddy"
	SharedName    = "shared.caddy"
)

// What bounds an operation that writes, well inside the three minutes the
// controller gives a command: the whole run, the wait for another one, and one
// request to a site, which outlasts the few seconds a Caddyfile may have a
// request wait for an app that is restarting. Putting files back has a time of
// its own (backLimit).
const (
	runLimit  = 90 * time.Second
	lockWait  = 30 * time.Second
	siteTry   = 8 * time.Second
	sitePause = 250 * time.Millisecond
)

// SitesRequest is what sites:apply reads on standard input.
type SitesRequest struct {
	// Token reads the contents of the machine's one repository.
	Token secret.Value `json:"token"`
	// Approved is what a person approved, by its name (Approval).
	Approved string `json:"approved,omitempty"`
	// Must is the site the change is of, which has to answer. Any other that is
	// new and silent is told, and undoes nothing.
	Must string `json:"must,omitempty"`
}

// How a sites:apply ended.
const (
	// SitesApplied is that the server stands at the commit, whether this run
	// or an earlier one brought it there.
	SitesApplied = "applied"
	// SitesWait is that the commit's Caddyfile differs from the installed one,
	// or its sites lose a line that stands (Loses), and the request does not
	// approve that. Nothing changed.
	SitesWait = "waits_for_approval"
	// SitesRefused is that the server stands as it did before.
	SitesRefused = "refused"
	// SitesFailed is a run that reached no ruling: the machine, git or docker
	// stopped it.
	SitesFailed = "failed"
)

// SitesAnswer is what sites:apply prints.
type SitesAnswer struct {
	Version string `json:"version"`
	// Commit is what the default branch holds, Judged its files, and Stood
	// the ones they would replace.
	Commit  string `json:"commit"`
	Judged  Files  `json:"judged"`
	Stood   Files  `json:"stood"`
	Outcome string `json:"outcome"`
	// WaitsFor is the name of what an approval is waited for (Approval).
	WaitsFor string `json:"waits_for,omitempty"`
	// Fault is why it was refused or failed.
	Fault *Fault `json:"fault,omitempty"`
	// Changed is whether this run is what brought the server to the commit.
	Changed bool `json:"changed,omitempty"`
	// ServedAt is when Caddy loaded the commit's files, absent where they were
	// refused, and AnsweredAt when every name had been asked.
	ServedAt   string `json:"served_at,omitempty"`
	AnsweredAt string `json:"answered_at,omitempty"`
	// Sites is each site of the commit, then each other name its Caddyfile
	// serves, as Caddy answered for it while it ran that commit, and empty
	// where Caddy never did.
	Sites []SiteAnswer `json:"sites"`
}

// Fault is why a file or a run was refused, and the line of the server's
// folder that is why: no file where none is.
type Fault struct {
	File string `json:"file"`
	Line int    `json:"line"`
	Said string `json:"said"`
}

func (f *Fault) Error() string { return f.Said }

// SiteAnswer is whether a name answered: its own service through Caddy, or
// Caddy itself where the name forwards to none.
type SiteAnswer struct {
	Name    string `json:"name"`
	Answers bool   `json:"answers"`
	// Untrusted is that Caddy showed a certificate of an authority this server
	// does not trust, so the name was asked nothing.
	Untrusted bool `json:"untrusted,omitempty"`
}

// ruling is an outcome other than applied. Any other error is a run that
// reached none.
type ruling struct {
	outcome string
	*Fault
	// caddys is what Caddy itself said, for the operation whose files are its
	// caller's own.
	caddys string
}

func refusal(format string, args ...any) error {
	return &ruling{outcome: SitesRefused, Fault: &Fault{Said: fmt.Sprintf(format, args...)}}
}

// ReverseProxy is the folder of a repository that holds one for each server, by
// its machine's name in HQ.
const ReverseProxy = "reverse-proxy"

// Site is one site of a sites.caddy.
type Site struct {
	// Snippet is the snippet of the Caddyfile its line imports, and Upstream
	// the port of the server itself it forwards to.
	Name, Snippet, Upstream string
	// Note is the comment directly above its line, "" for none.
	Note string
	// Line is the number of its line, 0 for a site no file holds yet.
	Line int
}

// String is its own line, and Lines that with its note above.
func (s Site) String() string {
	return "import " + s.Snippet + " " + s.Name + " " + s.Upstream
}

func (s Site) Lines() []string {
	if s.Note == "" {
		return []string{s.String()}
	}
	return []string{"# " + s.Note, s.String()}
}

// Holds is whether a sites.caddy may hold the site: each part is what its one
// form admits (contract.gen.go), so none ends its line and starts another. An
// upstream is a port, so no line reaches another machine, a Unix socket,
// another scheme or a path. A note holds no brace, since Caddy replaces {$VAR}
// before it knows a comment. A name is in the one spelling it is compared by,
// and may be a lone label: it holds no wildcard, placeholder, port, slash or
// address, and Caddy refuses the one word its syntax could take for a directive
// in a site's place ("import").
//
//go:generate yq --input-format json --output-format yaml --split-exp "\"contract.gen.go\"" --from-file contract.yq ../api/hq-controller.openapi.json
func (s Site) Holds() bool {
	return siteName.MatchString(s.Name) && s.Name == strings.ToLower(strings.TrimSuffix(s.Name, ".")) && siteSnippet.MatchString(s.Snippet) &&
		siteUpstream.MatchString(s.Upstream) && siteNote.MatchString(s.Note)
}

// ReadSites is every site of a sites.caddy in its order, or the Fault the whole
// file is refused for: a line is a comment, a site or empty, and no name has two.
func ReadSites(text []byte) ([]Site, error) {
	sites, named, note, number := []Site{}, map[string]int{}, "", 0
	for line := range strings.SplitSeq(string(text), "\n") {
		number++
		if comment, is := strings.CutPrefix(line, "#"); line == "" || is && siteNote.MatchString(comment) {
			note = strings.TrimSpace(comment)
			continue
		}
		site := Site{Note: note, Line: number}
		if words := strings.Split(line, " "); len(words) == 4 && words[0] == "import" {
			site.Snippet, site.Name, site.Upstream = words[1], words[2], words[3]
		}
		if !site.Holds() {
			return nil, unread(number, "is not a site, a comment or empty")
		}
		if first := named[site.Name]; first != 0 {
			return nil, unread(number, "names %s, which line %d names", site.Name, first)
		}
		named[site.Name], note = number, ""
		sites = append(sites, site)
	}
	return sites, nil
}

// Loses is what next takes from the sites that stood, notes aside: "- " and each
// line it lacks, one that is no site among them, and "+ " and each new line
// of a name that lost its own, or on a port that standing lines, the
// whole Caddyfile's own among them, serve only another way. Snippets are compared and
// never ranked, since whom one lets in is the Caddyfile's to say.
func Loses(caddyfile, stood, next string) []string {
	lost, gone, ways := []string{}, map[string]bool{}, map[string][]string{}
	standing, kept := siteLines(stood), siteLines(next)
	for _, line := range standing {
		if !slices.Contains(kept, line) {
			lost = append(lost, "- "+line)
			gone[imports(line).Name] = true
		}
	}
	for _, line := range slices.Concat(siteLines(caddyfile), standing) {
		site := imports(line)
		ways[site.Upstream] = append(ways[site.Upstream], site.Snippet)
	}
	for _, line := range kept {
		site := imports(line)
		if way := ways[site.Upstream]; !slices.Contains(standing, line) && (gone[site.Name] || way != nil && !slices.Contains(way, site.Snippet)) {
			lost = append(lost, "+ "+line)
		}
	}
	slices.Sort(lost)
	return lost
}

// siteLines is each line of text but its comments and empty ones.
func siteLines(text string) []string {
	return slices.DeleteFunc(strings.Split(text, "\n"), func(line string) bool { return line == "" || line[0] == '#' })
}

// imports is the site a line of either file imports, the zero Site where it
// imports none.
func imports(line string) Site {
	if words := strings.Fields(line); strings.HasPrefix(line, "import ") && len(words) > 3 {
		return Site{Snippet: words[1], Name: words[2], Upstream: words[3]}
	}
	return Site{}
}

// Approval is the name an approval gives of a Caddyfile, by its git blob, and of
// the shared file and the lines lost beside it. A later line that takes nothing
// leaves the name as it was, and any other loss does not.
func Approval(files Files, lost []string) string {
	if files.Shared != "" {
		lost = append([]string{files.Shared}, lost...)
	}
	if len(lost) == 0 {
		return files.Caddyfile
	}
	return Blob([]byte(files.Caddyfile + "\n" + strings.Join(lost, "\n")))
}

func unread(line int, format string, args ...any) error {
	return &Fault{SitesName, line, fmt.Sprintf("line %d of %s ", line, SitesName) + fmt.Sprintf(format, args...)}
}

// A snippet of a Caddyfile, "(app) {" to its own closing brace, and the lines
// that import the sites and the shared file.
var (
	snippetBlock = regexp.MustCompile(`(?m)^\((\S+)\)[ \t]*\{\n(?:[^}\n].*\n|\n)*\}`)
	sitesImport  = regexp.MustCompile(`(?m)^import ` + regexp.QuoteMeta(SitesName) + `[ \t]*$`)
	sharedImport = regexp.MustCompile(`(?m)^import ` + regexp.QuoteMeta(SharedName) + `[ \t]*$`)
)

// Shares is whether a Caddyfile imports the shared file, on a line of its own.
func Shares(caddyfile string) bool { return sharedImport.MatchString(caddyfile) }

// Whole is a Caddyfile as Caddy reads it, the shared file's text in place of
// the line that imports it, or the Fault of one that imports it where there is
// none (nil).
func Whole(caddyfile string, shared []byte) (string, error) {
	if at := sharedImport.FindStringIndex(caddyfile); at != nil && shared == nil {
		line := 1 + strings.Count(caddyfile[:at[0]], "\n")
		return caddyfile, &Fault{CaddyfileName, line, fmt.Sprintf("line %d of %s imports %s, which is not in %s: add the file there, or take out the line",
			line, CaddyfileName, SharedName, ReverseProxy)}
	}
	return sharedImport.ReplaceAllLiteralString(caddyfile, string(shared)), nil
}

// Snippets is each snippet of a whole Caddyfile a site's line can import: one that
// takes the line's name and port, and stands above the import, since Caddy
// knows a snippet only below its definition.
func Snippets(caddyfile string) []string {
	found := []string{}
	at := sitesImport.FindStringIndex(caddyfile)
	if at == nil {
		return found
	}
	for _, block := range snippetBlock.FindAllStringSubmatch(caddyfile[:at[0]], -1) {
		if siteSnippet.MatchString(block[1]) && strings.Contains(block[0], "{args[0]}") && strings.Contains(block[0], "{args[1]}") {
			found = append(found, block[1])
		}
	}
	return found
}

// CheckSites is the command that judges a server's folder in a checkout, for
// the lint of the repository that holds it.
const CheckSites = "sites:check"

func checkFolder(folder string) error {
	caddyfile, unread := os.ReadFile(filepath.Join(folder, CaddyfileName))
	text, unlisted := os.ReadFile(filepath.Join(folder, SitesName))
	shared, unshared := standing(filepath.Join(folder, "..", SharedName))
	if err := cmp.Or(unread, unlisted, unshared); err != nil {
		return refuse("%v", err)
	}
	_, unread = ReadSites(text)
	_, unshared = Whole(string(caddyfile), shared)
	if err := cmp.Or(unread, unshared); err != nil {
		return refuse("%s: %v", folder, err)
	}
	return nil
}

// source is the address and folder this machine's Caddy files are kept at, as
// its administrator wrote them down.
type source struct {
	Repository string `json:"repository"`
	Folder     string `json:"folder"`
}

var (
	addressShape  = regexp.MustCompile(`^https://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9_.-]+)+$`)
	folderShape   = regexp.MustCompile(`^[a-z0-9-]+(/[a-z0-9-]+)*$`)
	objectShape   = regexp.MustCompile(`^[0-9a-f]{40}$`)
	signatureKind = regexp.MustCompile(`^(?:.+\n)*?gpgsig -{5}BEGIN (SSH|PGP) SIGNATURE-{5}\n`)
	tokenShape    = regexp.MustCompile(`^[\x21-\x7e]{1,512}$`)
)

func (r Receiver) source() (source, error) {
	var from source
	data, err := ownfile.Read(r.SourceFile, r.UID, 0o022, MaxBody)
	if failed, ok := errors.AsType[*os.PathError](err); ok {
		err = failed.Err
	}
	if err != nil {
		return from, refuse("This machine names no repository for its Caddy files (%s): %v.", r.SourceFile, err)
	}
	if jsonv2.Unmarshal(data, &from, jsonv2.RejectUnknownMembers(true)) != nil ||
		!addressShape.MatchString(from.Repository) || !folderShape.MatchString(from.Folder) {
		return from, refuse("%s does not name the https address of one repository and one folder.", r.SourceFile)
	}
	return from, nil
}

// tool is what a program prints, run in Checkout, its home, repository and
// keyring: no configuration, hook, credential or key of root's or the machine's
// takes part. It reaches no host unless env allows a protocol, writes no file
// over 64 MiB, in the 512 bytes ulimit counts, and fails with its last line.
func (r Receiver) tool(ctx context.Context, env []string, args ...string) ([]byte, error) {
	command := r.Command(ctx, "sh", append([]string{"-c", `ulimit -f 131072 && exec "$@"`, "sh"}, args...)...)
	command.Dir, command.Env = r.Checkout, append(append(command.Env, "HOME="+r.Checkout, "GIT_DIR="+r.Checkout, "GNUPGHOME="+r.Checkout,
		"GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL="+os.DevNull, "GIT_TERMINAL_PROMPT=0", "GIT_ALLOW_PROTOCOL="), env...)
	out, err := command.Output()
	if exited, ok := errors.AsType[*exec.ExitError](err); ok {
		err = errors.New(string(lastLine(exited.Stderr)))
	}
	return append([]byte{}, out...), cmp.Or(ctx.Err(), err)
}

func lastLine(said []byte) []byte {
	said = bytes.TrimSpace(said)
	return said[bytes.LastIndexByte(said, '\n')+1:]
}

// fetch brings the commit the repository's default branch holds into Checkout,
// and is its name. A git host takes the token as any account's password, and
// leaves out a file over 1 MiB.
func (r Receiver) fetch(ctx context.Context, token secret.Value, address string) (string, error) {
	err := errors.Join(os.RemoveAll(r.Checkout), os.Mkdir(r.Checkout, 0o700))
	if _, unmade := r.tool(ctx, nil, "git", "init", "--quiet", "--bare", "--template="); err != nil || unmade != nil {
		return "", errors.Join(err, unmade)
	}
	login := base64.StdEncoding.EncodeToString([]byte("x-access-token:" + token.Reveal()))
	if _, err := r.tool(ctx, []string{"GIT_ALLOW_PROTOCOL=https", "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=http.extraHeader", "GIT_CONFIG_VALUE_0=Authorization: Basic " + login},
		"git", "-c", "http.followRedirects=false", "-c", "fetch.unpackLimit=1", "fetch", "--quiet", "--depth=1", "--filter=blob:limit=1m", "--no-tags", address, "HEAD"); err != nil {
		return "", fmt.Errorf("git could not fetch %s: %w", address, err)
	}
	commit, err := r.tool(ctx, nil, "git", "rev-parse", "FETCH_HEAD")
	return string(bytes.TrimSpace(commit)), err
}

// verify refuses a commit that no key this machine accepts has signed.
func (r Receiver) verify(ctx context.Context, commit string) error {
	text, err := r.tool(ctx, nil, "git", "cat-file", "commit", commit)
	kind := signatureKind.FindSubmatch(text)
	if kind == nil {
		return cmp.Or(err, refusal("the commit has no SSH or OpenPGP signature. Merge the change on the git host, set to sign what it merges"))
	}
	keys := map[string]string{"SSH": r.SSHKeys, "PGP": r.PGPKeys}[string(kind[1])]
	_, err = ownfile.Read(keys, r.UID, 0o022, MaxBody)
	if err == nil && keys == r.PGPKeys {
		_, err = r.tool(ctx, nil, "gpg", "--batch", "--quiet", "--output", "pubring.gpg", "--dearmor", keys)
	}
	if err != nil {
		return refuse("This machine has no key to check the commit's %s signature by: %v. Put the git host's public key in %s, which only root may write.", kind[1], err, keys)
	}
	if _, err = r.tool(ctx, nil, "git", "-c", "gpg.ssh.allowedSignersFile="+r.SSHKeys, "verify-commit", commit); err == nil {
		return nil
	}
	return cmp.Or(ctx.Err(), refusal("no key in %s signed the commit. Merge the change on the git host, or add the key it signs with there", keys))
}

// Blob is the name git gives content, "" for no file.
func Blob(content []byte) string {
	if content == nil {
		return ""
	}
	sum := sha1.Sum(append(fmt.Appendf(nil, "blob %d\x00", len(content)), content...)) //nolint:gosec // G401: the same name, and git takes no object made to collide
	return hex.EncodeToString(sum[:])
}

// applySites brings this server to what git holds and prints how that ended,
// a run that reached no ruling included.
func (r Receiver) applySites(ctx context.Context, stdin io.Reader, stdout io.Writer) error {
	body, err := readBody(stdin)
	if err != nil {
		return err
	}
	var asked SitesRequest
	if jsonv2.Unmarshal(body, &asked, jsonv2.RejectUnknownMembers(true)) != nil ||
		!asked.Token.Holds(tokenShape.MatchString) || asked.Approved != "" && !objectShape.MatchString(asked.Approved) ||
		asked.Must != "" && !siteName.MatchString(asked.Must) {
		// The decoder's error quotes its input, which holds the token.
		return refuse("Refusing: the request is not a token, the name of what was approved and the site that must answer.")
	}
	answer := SitesAnswer{Version: Version, Outcome: SitesApplied, Sites: []SiteAnswer{}}
	if err := r.toHead(ctx, asked, &answer); err != nil {
		if ruled, ok := errors.AsType[*ruling](err); ok {
			answer.Outcome, answer.Fault = ruled.outcome, ruled.Fault
		} else {
			answer.Outcome, answer.Fault = SitesFailed, &Fault{Said: err.Error()}
		}
	}
	return json.NewEncoder(stdout).Encode(answer)
}

// caddyFiles is a server's files, nil for one that is not there.
type caddyFiles struct{ Caddyfile, Shared, Sites []byte }

// blobs names the shared file only where the Caddyfile imports it.
func (c caddyFiles) blobs() Files {
	named := Files{Caddyfile: Blob(c.Caddyfile), Sites: Blob(c.Sites)}
	if Shares(string(c.Caddyfile)) {
		named.Shared = Blob(c.Shared)
	}
	return named
}

func (c caddyFiles) whole() (string, error) { return Whole(string(c.Caddyfile), c.Shared) }

func (r Receiver) files(c caddyFiles) []installation {
	return []installation{r.file(r.Caddyfile, c.Caddyfile), r.file(r.SharedFile, c.Shared), r.file(r.SitesFile, c.Sites)}
}

// standing is the files that are installed.
func (r Receiver) standing() (caddyFiles, error) {
	caddyfile, unread := standing(r.Caddyfile)
	shared, unshared := standing(r.SharedFile)
	sites, unlisted := standing(r.SitesFile)
	return caddyFiles{caddyfile, shared, sites}, cmp.Or(unread, unshared, unlisted)
}

// mark is the file that holds the files a load replaced until they are judged.
func (r Receiver) mark() string { return r.Caddyfile + ".replaced" }

// restore puts back what a run replaced and was cut off before it judged, so
// what stands was always judged. Files Caddy does not load, or a Caddy that is
// stopped, stop nothing: the mark stays, and what is asked next goes on.
func (r Receiver) restore(ctx context.Context) error {
	data, err := standing(r.mark())
	if err != nil || data == nil {
		return err
	}
	var stood caddyFiles
	if err := json.Unmarshal(data, &stood); err != nil {
		return fmt.Errorf("%s does not hold the files a load replaced: %w", r.mark(), err)
	}
	if err := r.put(r.files(stood)...); err != nil {
		return err
	}
	_ = r.settled(ctx)
	return ctx.Err()
}

// settled has Caddy load installed files that were judged, and takes the mark
// away once it runs them.
func (r Receiver) settled(ctx context.Context) error {
	if err := r.reload(ctx); err != nil {
		return err
	}
	return r.install(installation{path: r.mark()})
}

// toHead judges the default branch's commit, and loads it where it differs
// from what is installed.
func (r Receiver) toHead(ctx context.Context, asked SitesRequest, answer *SitesAnswer) error {
	from, err := r.source()
	if err != nil {
		return err
	}
	ctx, stop := context.WithTimeout(ctx, runLimit)
	defer stop()
	// Taken before git is asked, so a run that read an older commit never
	// installs it over a newer one.
	release, err := r.alone(ctx)
	if err != nil {
		return err
	}
	defer release()
	state, err := r.state(ctx)
	if err != nil {
		return err
	}
	if !state.Running {
		return refuse("Caddy is not running on this server.")
	}
	stood, err := r.standing()
	if err != nil {
		return err
	}
	answer.Stood = stood.blobs()

	defer os.RemoveAll(r.Checkout)
	if answer.Commit, err = r.fetch(ctx, asked.Token, from.Repository); err != nil {
		return err
	}
	if err := r.verify(ctx, answer.Commit); err != nil {
		return err
	}
	next, err := r.held(ctx, answer.Commit, from.Folder)
	if err != nil {
		return err
	}
	answer.Judged = next.blobs()
	sites, unread := ReadSites(next.Sites)
	_, unshared := next.whole()
	if fault, ok := errors.AsType[*Fault](cmp.Or(unread, unshared)); ok {
		return &ruling{outcome: SitesRefused, Fault: fault}
	}
	// Files that stand without the shared one they import have only their own lines.
	whole, _ := stood.whole()
	lost := Loses(whole, string(stood.Sites), string(next.Sites))
	if name := Approval(answer.Judged, lost); asked.Approved != name && (len(lost) != 0 || answer.Judged.Reviewed() != answer.Stood.Reviewed()) {
		answer.WaitsFor = name
		return &ruling{outcome: SitesWait}
	}
	if answer.Judged != answer.Stood {
		return r.load(ctx, asked.Must, stood, next, sites, answer)
	}
	// Loaded all the same: whatever else wrote these files may not have had
	// Caddy load them.
	config, err := r.caddy(ctx, "adapt", "--config", caddyfile)
	if err != nil {
		return err
	}
	hosts, err := r.hosts(config, sites)
	if err != nil {
		return err
	}
	if err := r.settled(ctx); err != nil {
		return err
	}
	return r.judge(ctx, hosts, nil, asked.Must, answer)
}

// held is the files a commit holds for the server of folder, with the shared
// one where its Caddyfile imports it and the commit has it.
func (r Receiver) held(ctx context.Context, commit, folder string) (next caddyFiles, err error) {
	read := func(at string) []byte {
		text, failed := r.tool(ctx, nil, "git", "cat-file", "blob", commit+":"+at)
		if failed != nil {
			err = cmp.Or(err, fmt.Errorf("git could not read %s: %w", at, failed))
		}
		return text
	}
	next.Caddyfile, next.Sites = read(folder+"/"+CaddyfileName), read(folder+"/"+SitesName)
	if err != nil || !Shares(string(next.Caddyfile)) {
		return next, err
	}
	shared := path.Join(path.Dir(folder), SharedName)
	listed, err := r.tool(ctx, nil, "git", "ls-tree", "--name-only", commit, "--", shared)
	if err == nil && len(listed) != 0 {
		next.Shared = read(shared)
	}
	return next, err
}

func (r Receiver) stamp() string { return r.Now().UTC().Format(time.RFC3339) }

// load puts next in place of stood, and stood back where Caddy refuses next, a
// name that answered stops, or the one that must answer never does.
func (r Receiver) load(ctx context.Context, must string, stood, next caddyFiles, sites []Site, answer *SitesAnswer) error {
	const candidate = candidateDir + "/" + CaddyfileName
	files := []tarFile{{CaddyfileName, next.Caddyfile}, {SitesName, next.Sites}}
	if next.Shared != nil {
		files = append(files, tarFile{SharedName, next.Shared})
	}
	if err := r.stage(ctx, io.Discard, io.Discard, files...); err != nil {
		return fmt.Errorf("the files could not be copied to Caddy's container: %w", err)
	}
	judged, err := r.caddy(ctx, "adapt", "--validate", "--config", candidate)
	if err != nil {
		return err
	}
	hosts, err := r.hosts(judged, sites)
	if err != nil {
		return err
	}

	// Each name is asked first as the installed files serve it, or as the new
	// ones do where those no longer read.
	standing := hosts
	if config, err := r.caddy(ctx, "adapt", "--config", caddyfile); err == nil {
		if standing, err = r.hosts(config, nil); err != nil {
			return err
		}
	}
	stoodUp := map[string]bool{}
	for _, before := range r.ask(ctx, standing, nil) {
		stoodUp[before.Name] = before.Answers
	}
	replaced, err := json.Marshal(stood)
	if err != nil {
		return err
	}
	if err := r.exchange(ctx, r.files(stood), append([]installation{r.file(r.mark(), replaced)}, r.files(next)...), func() error {
		if err := r.take(ctx, judged); err != nil {
			return err
		}
		return r.judge(ctx, hosts, stoodUp, must, answer)
	}); err != nil {
		return err
	}
	answer.Changed = true
	return r.install(installation{path: r.mark()})
}

// judge asks every name of the files Caddy has just loaded, into answer, and
// refuses them where one that stoodUp is silent now, or the one that must
// answer is.
func (r Receiver) judge(ctx context.Context, hosts []host, stoodUp map[string]bool, must string, answer *SitesAnswer) error {
	served, awaited := r.stamp(), maps.Collect(maps.All(stoodUp))
	if must != "" {
		awaited[must] = true
	}
	answer.Sites = r.ask(ctx, hosts, awaited)
	answer.AnsweredAt = r.stamp()
	silent := []string{}
	for _, after := range answer.Sites {
		if awaited[after.Name] && !after.Answers && (stoodUp[after.Name] || !after.Untrusted) {
			silent = append(silent, after.Name)
		}
	}
	if len(silent) != 0 {
		return refusal("no answer through Caddy from %s", strings.Join(silent, ", "))
	}
	answer.ServedAt = served
	return nil
}

// asInstalled is a config judged in candidateDir as it reads where its files
// are installed: a file server hides the Caddyfile that declares it by its path.
var asInstalled = strings.NewReplacer(candidateDir+"/"+CaddyfileName, caddyfile,
	candidateDir+"/"+SharedName, configDir+"/"+SharedName, candidateDir+"/"+SitesName, configDir+"/"+SitesName)

// take has Caddy load the installed files, once they read inside its container
// as the config that was judged: a container that mounts another file, or a
// Caddyfile that imports another sites.caddy, would reload without complaint
// and serve something else. A Caddyfile that moves the admin endpoint is
// refused here, since Caddy is asked to reload where the new file says it
// listens and does not listen there yet.
func (r Receiver) take(ctx context.Context, judged []byte) error {
	installed, err := r.caddy(ctx, "adapt", "--config", caddyfile)
	if err != nil {
		return err
	}
	if string(installed) != asInstalled.Replace(string(judged)) {
		return refusal("Caddy's container does not read the installed files as the ones that were checked")
	}
	return r.reload(ctx)
}

// reload has Caddy load the installed files. It is always forced: Caddy does
// nothing for a config it already runs, and a new certificate leaves the
// config as it was.
func (r Receiver) reload(ctx context.Context) error {
	_, err := r.caddy(ctx, "reload", "--config", caddyfile, "--force")
	return err
}

// caddyPlace is where Caddy's own error says it stopped.
var caddyPlace = regexp.MustCompile(`(` + CaddyfileName + `|` + regexp.QuoteMeta(SharedName) + `|` + regexp.QuoteMeta(SitesName) + `):(\d+)`)

// caddy is what one of Caddy's own commands prints. One that fails is a
// ruling, worded by which it is and the line it stopped at: the last line it
// wrote, a log record's message or the line itself, may quote a secret.
func (r Receiver) caddy(ctx context.Context, args ...string) ([]byte, error) {
	var said bytes.Buffer
	out, err := r.dockerOutput(ctx, &said, append([]string{"exec", caddyContainer, "caddy"}, args...)...)
	if _, exited := errors.AsType[*exec.ExitError](err); !exited || ctx.Err() != nil {
		return out, cmp.Or(ctx.Err(), err)
	}
	last := lastLine(said.Bytes())
	var record struct {
		Message string `json:"msg"`
	}
	_ = json.Unmarshal(last, &record)
	fault := &Fault{Said: "caddy " + args[0] + " failed"}
	if places := caddyPlace.FindAllStringSubmatch(string(last), -1); len(places) > 0 {
		place := places[len(places)-1]
		fault.File = place[1]
		fault.Line, _ = strconv.Atoi(place[2])
		fault.Said += " at line " + place[2] + " of " + place[1]
	}
	return nil, &ruling{SitesRefused, fault, cmp.Or(record.Message, string(last))}
}

// host is a name Caddy serves, and whether it forwards what it is asked.
type host struct {
	name     string
	forwards bool
}

// caddyRoute is the part of a route that says whom it serves and whether it
// forwards.
type caddyRoute struct {
	Match []struct {
		Host []string `json:"host"`
	} `json:"match"`
	Handle []struct {
		Handler string       `json:"handler"`
		Routes  []caddyRoute `json:"routes"`
	} `json:"handle"`
}

// hosts is each site, then every other name the adapted config serves at Port.
// A wildcard or a placeholder is no one name to ask.
func (r Receiver) hosts(config []byte, sites []Site) ([]host, error) {
	var adapted struct {
		Apps struct {
			HTTP struct {
				Servers map[string]struct {
					Listen []string     `json:"listen"`
					Routes []caddyRoute `json:"routes"`
				} `json:"servers"`
			} `json:"http"`
		} `json:"apps"`
	}
	if err := json.Unmarshal(config, &adapted); err != nil {
		return nil, fmt.Errorf("the adapted config did not decode: %w", err)
	}
	served := map[string]bool{}
	for _, server := range adapted.Apps.HTTP.Servers {
		if slices.ContainsFunc(server.Listen, func(at string) bool { return strings.HasSuffix(at, ":"+r.Port) }) {
			forwards(server.Routes, served)
		}
	}
	found := []host{}
	for _, site := range sites {
		// A line the Caddyfile does not import is asked too, and is silent.
		does, is := served[site.Name]
		found = append(found, host{site.Name, does || !is})
		delete(served, site.Name)
	}
	for _, name := range slices.Sorted(maps.Keys(served)) {
		if !strings.ContainsAny(name, "*{") {
			found = append(found, host{name, served[name]})
		}
	}
	return found, nil
}

// forwards is whether any of routes does, and adds to served each name they
// match, by whether its own do.
func forwards(routes []caddyRoute, served map[string]bool) bool {
	found := false
	for _, route := range routes {
		does := false
		for _, handle := range route.Handle {
			does = forwards(handle.Routes, served) || handle.Handler == "reverse_proxy" || does
		}
		for _, match := range route.Match {
			for _, name := range match.Host {
				served[name] = served[name] || does
			}
		}
		found = found || does
	}
	return found
}

// ask asks every name once, at the same time, and asks one that must answer
// again until it does or SiteWait has passed. Every request goes to this
// machine's loopback, since Caddy's container uses the machine's network.
func (r Receiver) ask(ctx context.Context, hosts []host, must map[string]bool) []SiteAnswer {
	ctx, stop := context.WithTimeout(ctx, r.SiteWait)
	defer stop()
	door := &http.Transport{
		DisableKeepAlives: true,
		TLSClientConfig:   &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: r.Roots},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, net.JoinHostPort("127.0.0.1", r.Port))
		},
	}
	answers := make([]SiteAnswer, len(hosts))
	var asking sync.WaitGroup
	for i, each := range hosts {
		asking.Go(func() {
			answers[i] = answered(ctx, door, each)
			// A name whose authority is not trusted does not become so by waiting.
			for must[each.name] && !answers[i].Answers && !answers[i].Untrusted && clock.Sleep(ctx, sitePause) == nil {
				answers[i] = answered(ctx, door, each)
			}
		})
	}
	asking.Wait()
	return answers
}

// answered is whether a name answered within siteTry.
func answered(ctx context.Context, door http.RoundTripper, each host) SiteAnswer {
	ctx, stop := context.WithTimeout(ctx, siteTry)
	defer stop()
	answers, err := Ask(ctx, door, each.name, each.forwards)
	_, untrusted := errors.AsType[x509.UnknownAuthorityError](err)
	return SiteAnswer{Name: each.name, Answers: answers != nil && *answers, Untrusted: untrusted}
}

// Ask is whether name answers one request through door, and why the request
// failed. A redirect is the answer and is not followed, and no body is read.
//
// Caddy adds "Via: 1.1 Caddy" to a response it forwards (finalizeResponse in
// its reverseproxy.go) and to none it makes itself: its 502, 503 and 504 for a
// service it cannot reach, and its empty 200 for a name it has no site for. So
// a service answers with any status, and a name that forwards to none with any
// but a server's error. Where a name forwards and Caddy answered in its
// service's place with no error, as it refuses an address, nothing is known: nil.
func Ask(ctx context.Context, door http.RoundTripper, name string, forwards bool) (*bool, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://"+name+"/", http.NoBody)
	if err != nil {
		return nil, err
	}
	request.Header.Set("User-Agent", "severino-hq")
	answer, err := door.RoundTrip(request)
	if err != nil {
		return new(false), err
	}
	_ = answer.Body.Close()
	failed := answer.StatusCode >= http.StatusInternalServerError
	served := slices.ContainsFunc(answer.Header.Values("Via"), func(via string) bool { return strings.HasSuffix(via, " Caddy") })
	if forwards && !served && !failed {
		return nil, nil
	}
	return new(served || !failed), nil
}
