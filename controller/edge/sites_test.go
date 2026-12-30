package edge

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"net"
	"net/http"
	"net/http/cgi"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

const (
	sitesToken = "ghs_QZXJexampletoken"
	reviewed   = "admin localhost:2019\nimport sites.caddy\nresponds health.example.com\n"
	newer      = reviewed + "# newer\n"
	moved      = "admin unix//run/caddy.sock\nimport sites.caddy\n"
	broken     = "admin localhost:2019\nimport sites.caddy\nimport app health.example.com 9999\n"
	sharing    = "admin localhost:2019\nimport shared.caddy\nimport sites.caddy\nresponds health.example.com\nimport health\n"
	defaults   = "# Defaults\nimport app board.example.com 7070\n"
	photos     = "import app photos.example.com 2342\n"
	notes      = "import app notes.example.com 8080\n"
	private    = "import app wiki.example.home 8081\n"
)

// sitesLogin is the token as git sends it.
var sitesLogin = base64.StdEncoding.EncodeToString([]byte("x-access-token:" + sitesToken))

// server is an edge whose Caddy serves the sites it was last reloaded with,
// and whose repository is held here.
type server struct {
	*edge
	// caddyfile, sites and shared, "" for no such file, are what the repository's
	// next commit holds, signed as signing has git sign, and head the last one.
	head, caddyfile, sites, shared string
	signing                        []string
	repository                     string
	// home is root's own, trusts the authorities git trusts, moves whether the
	// git host answers with a redirect, and asked each request it had.
	home, trusts string
	moves        bool
	asked        []string
	// down is each service that does not answer, by its port.
	down []string
	// breaks is how a caddy command fails, by its name, and mounted what the
	// container reads in place of the installed Caddyfile.
	breaks  map[string]string
	mounted string
	// candidate is the archive tar in the container was handed.
	candidate string
	// must is the site the change asked for is of.
	must string
	// loaded is called once Caddy runs a new config.
	loaded func()

	mu      sync.Mutex
	running [3]string
}

func newServer(t *testing.T) *server {
	t.Helper()
	s := &server{edge: newEdge(t), caddyfile: reviewed, sites: photos, breaks: map[string]string{}, loaded: func() {}}
	s.write(CaddyfileName, reviewed)
	s.write(SitesName, photos)
	s.running = [3]string{reviewed, photos, ""}
	s.host.Answer = s.program

	served := issue(t, "*.example.com", time.Now().Add(time.Hour))
	caddy := httptest.NewUnstartedServer(http.HandlerFunc(s.serve))
	caddy.TLS = &tls.Config{MinVersion: tls.VersionTLS12}
	for _, each := range []certificatePair{served, issue(t, "*.example.home", time.Now().Add(time.Hour))} {
		certificate, err := tls.X509KeyPair([]byte(each.chain), []byte(each.key))
		if err != nil {
			t.Fatal(err)
		}
		caddy.TLS.Certificates = append(caddy.TLS.Certificates, certificate)
	}
	caddy.StartTLS()
	t.Cleanup(caddy.Close)
	s.Caddyfile, s.SitesFile, s.SharedFile = filepath.Join(s.dir, CaddyfileName), filepath.Join(s.dir, SitesName), filepath.Join(s.dir, SharedName)
	s.SourceFile = filepath.Join(s.dir, "source.json")
	s.Roots, s.SiteWait = x509.NewCertPool(), time.Second
	s.Roots.AppendCertsFromPEM([]byte(served.chain))
	_, s.Port, _ = net.SplitHostPort(caddy.Listener.Addr().String())
	s.hosted()
	return s
}

// hosted gives the server a repository on a git host of a private authority,
// which signs with an SSH key, and a root whose own configuration ends any git
// that reads it.
func (s *server) hosted() {
	folder := s.t.TempDir()
	s.repository, s.home, s.Checkout = filepath.Join(folder, "example", "apps"), filepath.Join(folder, "root"), filepath.Join(folder, "checkout")
	for _, dir := range []string{filepath.Join(s.repository, "reverse-proxy", "example-edge"), s.home} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			s.t.Fatal(err)
		}
	}
	s.at(filepath.Join(s.home, ".gitconfig"), "[unread")
	s.tool("git", "init", "--quiet")
	s.tool("git", "config", "uploadpack.allowFilter", "true")
	key := filepath.Join(folder, "key")
	s.signing = s.sshKey(key)
	s.SSHKeys, s.PGPKeys = filepath.Join(s.dir, "allowed_signers"), filepath.Join(s.dir, "keys.asc")
	s.at(s.SSHKeys, "* "+s.read(key+".pub"))

	backend := &cgi.Handler{
		Path: filepath.Join(s.tool("git", "--exec-path"), "git-http-backend"), Env: []string{"GIT_PROJECT_ROOT=" + folder, "GIT_HTTP_EXPORT_ALL=1", "GIT_CONFIG_GLOBAL=" + os.DevNull},
	}
	forge := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, request *http.Request) {
		s.asked = append(s.asked, request.URL.String())
		if _, password, _ := request.BasicAuth(); password != sitesToken {
			s.t.Errorf("asked %s without the token", request.URL)
		}
		if s.moves {
			http.Redirect(w, request, "/moved"+request.URL.String(), http.StatusFound)
			return
		}
		backend.ServeHTTP(w, request)
	}))
	s.t.Cleanup(forge.Close)
	s.trusts = filepath.Join(folder, "authority.pem")
	s.at(s.trusts, string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: forge.Certificate().Raw})))
	s.write("source.json", fmt.Sprintf(`{"repository":"%s/example/apps","folder":"reverse-proxy/example-edge"}`, forge.URL))
}

func (s *server) at(path, body string) {
	s.t.Helper()
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		s.t.Fatal(err)
	}
}

// tool is what a real program prints in the repository.
func (s *server) tool(args ...string) string {
	s.t.Helper()
	command := hostcore.Process(context.Background(), []string{"PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=" + os.DevNull}, args[0], args[1:]...)
	command.Dir = s.repository
	out, err := command.CombinedOutput()
	if err != nil {
		s.t.Fatalf("%v: %v: %s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

// sshKey makes a key at path, and is how git signs with it.
func (s *server) sshKey(path string) []string {
	s.tool("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path)
	return []string{"-c", "gpg.format=ssh", "-c", "user.signingKey=" + path, "-c", "commit.gpgSign=true"}
}

// commits is the repository holding what it is to, in one commit more where it
// does not yet.
func (s *server) commits() {
	folder := filepath.Join(s.repository, "reverse-proxy", "example-edge")
	shared := filepath.Join(s.repository, "reverse-proxy", SharedName)
	if s.head != "" && s.read(filepath.Join(folder, CaddyfileName)) == s.caddyfile && s.read(filepath.Join(folder, SitesName)) == s.sites && s.read(shared) == s.shared {
		return
	}
	if s.shared != "" {
		s.at(shared, s.shared)
	}
	s.at(filepath.Join(folder, CaddyfileName), s.caddyfile)
	s.at(filepath.Join(folder, SitesName), s.sites)
	s.tool("git", "add", "--all")
	s.tool(slices.Concat([]string{"git", "-c", "user.name=Example", "-c", "user.email=person@example.com"}, s.signing, []string{"commit", "--quiet", "--message=m"})...)
	s.head = s.tool("git", "rev-parse", "HEAD")
}

// fetches runs the receiver's own git and gpg, as root has them, and holds the
// token to the one command that sends it.
func (s *server) fetches(c hosttest.Call) error {
	if strings.Contains(c.Line, " fetch ") {
		s.commits()
	} else if strings.Contains(strings.Join(c.Env, "\n"), sitesLogin) {
		s.t.Errorf("%s is handed the token", c.Line)
	}
	program := hostcore.Process(c.Ctx, append([]string{"PATH=" + os.Getenv("PATH"), "HOME=" + s.home, "GIT_SSL_CAINFO=" + s.trusts}, c.Env...), c.Args[0], c.Args[1:]...)
	program.Dir = c.Dir
	out, err := program.Output()
	_, _ = c.Stdout.Write(out)
	_ = filepath.WalkDir(s.Checkout, func(path string, entry fs.DirEntry, _ error) error {
		if entry != nil && entry.Type().IsRegular() && strings.Contains(s.read(path), sitesLogin) {
			s.t.Errorf("%s holds the token", path)
		}
		return nil
	})
	return err
}

// serve is Caddy answering a name: a service's own answer carries Via, and
// what Caddy says itself does not.
func (s *server) serve(w http.ResponseWriter, request *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	w.Header().Set("Server", "Caddy")
	for line := range strings.Lines(strings.Join(s.running[:], "")) {
		words := strings.Fields(line)
		if len(words) != 4 || words[2] != request.Host {
			continue
		}
		if slices.Contains(s.down, words[3]) {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		w.Header().Set("Via", "1.1 Caddy")
		// A service that fails on its own is one Caddy reaches.
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
}

// adapted is the files as Caddy's adapter shapes them: a route for each line
// that names a host, the path a file server at them hides, and here the text
// itself, so no two files read alike.
func (s *server) adapted(at string, files [3]string) string {
	type o = map[string]any
	routes := []o{}
	for line := range strings.Lines(strings.Join(files[:], "")) {
		words := strings.Fields(line)
		handler, name := "reverse_proxy", ""
		switch {
		case len(words) == 4:
			name = words[2]
		case words[0] == "responds":
			handler, name = "static_response", words[1]
		default:
			continue
		}
		routes = append(routes, o{"match": []o{{"host": []string{name}}},
			"handle": []o{{"handler": "subroute", "routes": []o{{"handle": []o{{"handler": handler}}}}}}})
	}
	config, _ := json.Marshal(o{"text": files, "hide": at + "/Caddyfile", "apps": o{"http": o{"servers": o{"srv0": o{"listen": []string{"127.0.0.1:" + s.Port}, "routes": routes}}}}})
	return string(config)
}

func (s *server) program(c hosttest.Call) error {
	switch {
	case c.Is("sh -c "):
		return s.fetches(c)
	case c.Is("docker exec -i caddy tar -x -C /tmp"):
		s.candidate = c.Given()
		return nil
	case c.Line == asksState || s.stopped:
		return s.answer(c)
	case !c.Is("docker exec caddy caddy "):
		s.t.Errorf("ran %s", c.Line)
		return nil
	}
	if said, broken := s.breaks[c.Args[4]]; broken {
		return c.Fails(`{"level":"info","msg":"using config"}` + "\n" + `{"level":"error","msg":"` + said + `"}` + "\n")
	}
	files := s.holds()
	if s.mounted != "" {
		files[0] = s.mounted
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	switch line := strings.TrimPrefix(c.Line, "docker exec caddy caddy "); line {
	case "adapt --validate --config /tmp/Caddyfile":
		return c.Says(s.adapted("/tmp", s.staged()))
	case "adapt --config /etc/caddy/Caddyfile":
		return c.Says(s.adapted("/etc/caddy", files))
	case "reload --config /etc/caddy/Caddyfile --force":
		// Caddy is asked where the file says it listens.
		if asked, _, _ := strings.Cut(files[0], "\n"); !strings.HasPrefix(s.running[0], asked) {
			return c.Fails("Error: no answer at " + asked)
		}
		if s.running != files {
			s.running = files
			s.loaded()
		}
	default:
		return c.Fails("Error: ran " + line)
	}
	return nil
}

// holds is the files installed, "" for none.
func (s *server) holds() [3]string {
	return [3]string{s.read(s.Caddyfile), s.read(s.SitesFile), s.read(s.SharedFile)}
}

// staged is the files the container was handed.
func (s *server) staged() (files [3]string) {
	archive := tar.NewReader(strings.NewReader(s.candidate))
	for i, name := range []string{CaddyfileName, SitesName, SharedName} {
		header, err := archive.Next()
		if i == 2 && err == io.EOF {
			break
		}
		if err != nil || header.Name != name {
			s.t.Fatalf("the container was handed %v (%v)", header, err)
		}
		data, _ := io.ReadAll(archive)
		files[i] = string(data)
	}
	return files
}

// apply is one sites:apply, whose token shows nowhere.
func (s *server) apply(ctx context.Context, stdin string) (int, SitesAnswer, string) {
	s.t.Helper()
	var stdout, stderr bytes.Buffer
	code := s.Run(ctx, []string{OperationSitesApply}, strings.NewReader(stdin), &stdout, &stderr)
	if everything := stdout.String() + stderr.String() + strings.Join(s.host.Lines(), "\n"); strings.Contains(everything, "QZXJ") || strings.Contains(everything, sitesLogin) {
		s.t.Errorf("the token shows in %s", everything)
	}
	if _, err := os.Stat(s.Checkout); err == nil {
		s.t.Error("what was fetched is still there")
	}
	var answer SitesAnswer
	if code == 0 {
		if err := json.Unmarshal(stdout.Bytes(), &answer); err != nil {
			s.t.Fatalf("answered %q: %v", stdout.String(), err)
		}
	} else if stdout.Len() != 0 || stderr.Len() == 0 {
		s.t.Errorf("exit %d printed %q and said %q", code, stdout.String(), stderr.String())
	}
	return code, answer, stderr.String()
}

func sitesRequest(approved, must string) string {
	return fmt.Sprintf(`{"token":%q,"approved":%q,"must":%q}`, sitesToken, approved, must)
}

// What a server ends at is the commit's files or the ones it had, never some
// of each, on disk and in Caddy alike, whatever the commit holds and whatever
// fails. A line that stood goes, changes or has its port opened another way only
// once that is approved, by the name the server gave what it waits for.
func TestAServerStandsAtTheCommitOrWhereItStood(t *testing.T) {
	t.Parallel()
	const photo, note, wiki, health = "photos.example.com", "notes.example.com", "wiki.example.home", "health.example.com"
	both := []SiteAnswer{{photo, true, false}, {note, true, false}, {health, true, false}}
	const again = "import app photos.example.com 9999\n"
	// losing is what is waited for where photos gives way to sites under a Caddyfile.
	losing := func(caddyfile, sites string) string {
		return Approval(named([3]string{caddyfile}), Loses(reviewed, photos, sites))
	}
	shares := func(shared string) string { return Approval(named([3]string{sharing, "", shared}), nil) }
	stood := func(s *server) {
		s.write(CaddyfileName, sharing)
		s.write(SharedName, defaults)
		s.running, s.caddyfile, s.shared = [3]string{sharing, photos, defaults}, sharing, defaults
	}
	board := []SiteAnswer{{photo, true, false}, {"board.example.com", true, false}, {health, true, false}}
	lands := func(sites string) func(*server) { return func(s *server) { s.sites = sites } }
	for name, c := range map[string]struct {
		change   func(*server)
		approved string
		outcome  string
		reason   string
		sites    []SiteAnswer
	}{
		"a new site":                                   {func(s *server) { s.sites = photos + notes }, "", SitesApplied, "", both},
		"an approved Caddyfile":                        {func(s *server) { s.caddyfile, s.sites = newer, photos+notes }, Blob([]byte(newer)), SitesApplied, "", both},
		"another one approved":                         {func(s *server) { s.caddyfile = newer }, Blob([]byte(moved)), SitesWait, "", nil},
		"a note alone":                                 {lands("# Album\n" + photos), "", SitesApplied, "", []SiteAnswer{{photo, true, false}, {health, true, false}}},
		"a second name":                                {lands(photos + "import app notes.example.com 2342\n"), "", SitesApplied, "", both},
		"a second name let in another way":             {lands(photos + "import sso notes.example.com 2342\n"), "", SitesWait, "", nil},
		"no site left":                                 {lands(""), "", SitesWait, "", nil},
		"another snippet":                              {lands("import sso photos.example.com 2342\n"), "", SitesWait, "", nil},
		"another port":                                 {lands(again), "", SitesWait, "", nil},
		"another name":                                 {lands("import app notes.example.com 2342\n"), "", SitesWait, "", nil},
		"a Caddyfile approved, a site gone since":      {func(s *server) { s.caddyfile, s.sites = newer, "" }, Blob([]byte(newer)), SitesWait, "", nil},
		"a removal approved, another site since":       {lands(notes), losing(reviewed, ""), SitesApplied, "", []SiteAnswer{{note, true, false}, {health, true, false}}},
		"a removal approved, put back elsewhere since": {lands(again), losing(reviewed, ""), SitesWait, "", nil},
		"a port of the Caddyfile's own, another way": {func(s *server) {
			s.write(CaddyfileName, broken)
			s.running[0], s.caddyfile, s.sites = broken, broken, photos+"import sso notes.example.com 9999\n"
		}, "", SitesWait, "", nil},
		"a shared file imported first":   {func(s *server) { s.caddyfile, s.shared = sharing, defaults }, "", SitesWait, "", nil},
		"a shared file approved":         {func(s *server) { s.caddyfile, s.shared = sharing, defaults }, shares(defaults), SitesApplied, "", board},
		"a shared file nobody imports":   {func(s *server) { s.sites, s.shared = photos+notes, defaults }, "", SitesApplied, "", both},
		"a shared file that stands":      {stood, "", SitesApplied, "", board},
		"a shared file changed":          {func(s *server) { stood(s); s.shared += "# newer\n" }, "", SitesWait, "", nil},
		"another shared file approved":   {func(s *server) { stood(s); s.shared += "# newer\n" }, shares(defaults), SitesWait, "", nil},
		"a shared file imported no more": {func(s *server) { stood(s); s.caddyfile = reviewed }, Blob([]byte(reviewed)), SitesApplied, "", []SiteAnswer{{photo, true, false}, {health, true, false}}},
		"a port of the shared file's own, another way": {func(s *server) {
			stood(s)
			s.sites = photos + "import sso notes.example.com 7070\n"
		}, "", SitesWait, "", nil},
		"a shared file that is not there": {func(s *server) { s.caddyfile = sharing }, "", SitesRefused, "line 2 of Caddyfile imports shared.caddy, which is not in reverse-proxy", nil},
		"a shared file Caddy refuses": {func(s *server) {
			s.caddyfile, s.shared, s.breaks["adapt"] = sharing, defaults, "/tmp/shared.caddy:3 - Error during parsing: hunter2"
		}, shares(defaults), SitesRefused, "caddy adapt failed at line 3 of shared.caddy", nil},
		"a site that stops under a shared file": {
			func(s *server) {
				s.caddyfile, s.shared, s.down, s.must = sharing, defaults, []string{"7070"}, "board.example.com"
			},
			shares(defaults), SitesRefused, "from board.example.com", []SiteAnswer{{photo, true, false}, {"board.example.com", false, false}, {health, true, false}},
		},
		"standing sites that do not read": {func(s *server) {
			s.write(SitesName, photos+"respond hello\n")
			s.running[1] = photos + "respond hello\n"
		}, "", SitesWait, "", nil},
		"a name twice": {func(s *server) { s.sites = photos + notes + photos }, "", SitesRefused, "line 3 of sites.caddy names photos.example.com", nil},
		"what Caddy refuses": {func(s *server) {
			s.sites, s.breaks["adapt"] = photos+notes, "unrecognized directive: hunter2, at Caddyfile:75 import chain ['/etc/caddy/sites.caddy:1 (import app)']"
		}, "", SitesRefused, "caddy adapt failed at line 1 of sites.caddy", nil},
		"an admin endpoint moved": {func(s *server) { s.caddyfile = moved }, Blob([]byte(moved)), SitesRefused, "caddy reload failed", nil},
		"another file mounted": {
			func(s *server) { s.caddyfile, s.mounted = newer, reviewed },
			Blob([]byte(newer)), SitesRefused, "does not read the installed files", nil,
		},
		"the site asked for, down": {
			func(s *server) { s.sites, s.down, s.must = photos+notes, []string{"8080"}, note },
			"", SitesRefused, "from " + note, []SiteAnswer{{photo, true, false}, {note, false, false}, {health, true, false}},
		},
		"another new site that is down": {
			func(s *server) { s.sites, s.down = photos+notes, []string{"8080"} },
			"", SitesApplied, "", []SiteAnswer{{photo, true, false}, {note, false, false}, {health, true, false}},
		},
		"another site moved to where nothing answers, under a removal": {
			func(s *server) { s.sites, s.down = again, []string{"9999"} },
			losing(reviewed, again), SitesRefused, "from " + photo, []SiteAnswer{{photo, false, false}, {health, true, false}},
		},
		"a site moved to where nothing answers, its Caddyfile with it": {
			func(s *server) {
				s.caddyfile, s.sites, s.down = newer, again, []string{"9999"}
			},
			losing(newer, again), SitesRefused, "from " + photo, []SiteAnswer{{photo, false, false}, {health, true, false}},
		},
		"a name of the Caddyfile's own that stops": {
			func(s *server) { s.caddyfile, s.down = broken, []string{"9999"} },
			Blob([]byte(broken)), SitesRefused, "from " + health, []SiteAnswer{{photo, true, false}, {health, false, false}},
		},
		"a site that was down already": {
			func(s *server) { s.sites, s.down = photos+notes, []string{"2342"} },
			"", SitesApplied, "", []SiteAnswer{{photo, false, false}, {note, true, false}, {health, true, false}},
		},
		"a site whose authority this server does not trust": {
			func(s *server) { s.sites, s.must = photos+private, wiki },
			"", SitesApplied, "", []SiteAnswer{{photo, true, false}, {wiki, false, true}, {health, true, false}},
		},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newServer(t)
			c.change(s)
			want := s.stands()
			if c.outcome == SitesApplied {
				want[CaddyfileName], want[SitesName] = s.caddyfile, s.sites
				delete(want, SharedName)
				if Shares(s.caddyfile) {
					want[SharedName] = s.shared
				}
			}
			runs := [3]string{want[CaddyfileName], want[SitesName], want[SharedName]}
			// Asked again it ends the same, and changes nothing more.
			breaks := maps.Clone(s.breaks)
			waits := ""
			for range 2 {
				s.breaks = maps.Clone(breaks)
				code, answer, said := s.apply(t.Context(), sitesRequest(c.approved, s.must))
				why := ""
				if answer.Fault != nil {
					why = answer.Fault.Said
				}
				if code != 0 || answer.Commit != s.head || answer.Version != Version || c.outcome == SitesWait && answer.Judged != named([3]string{s.caddyfile, s.sites, s.shared}) || (answer.WaitsFor == "") != (c.outcome != SitesWait) ||
					(answer.ServedAt == "") != (c.outcome != SitesApplied) || answer.Outcome != c.outcome || !slices.Equal(answer.Sites, c.sites) ||
					!strings.Contains(why, c.reason) || (why == "") != (c.outcome != SitesRefused) || strings.Contains(why, "hunter2") {
					t.Fatalf("exit %d, answered %+v (%s): %s", code, answer, why, said)
				}
				delete(s.breaks, "adapt")
				if held := s.installed(); held == nil || *held != named(runs) {
					t.Fatalf("says it holds %v, want %v", held, want)
				}
				if !maps.Equal(s.stands(), want) || s.running != runs {
					t.Fatalf("holds %v and runs %v, want %v", s.stands(), s.running, want)
				}
				waits = answer.WaitsFor
			}
			if waits == "" {
				return
			}
			if _, answer, said := s.apply(t.Context(), sitesRequest(waits, "")); answer.Outcome != SitesApplied || s.holds() != [3]string{s.caddyfile, s.sites, s.shared} {
				t.Errorf("approved, answered %+v: %s", answer, said)
			}
		})
	}
}

// named is what git names each of a server's files.
func named(files [3]string) Files { return kept(files).blobs() }

func kept(files [3]string) caddyFiles {
	held := caddyFiles{Caddyfile: []byte(files[0]), Sites: []byte(files[1])}
	if files[2] != "" {
		held.Shared = []byte(files[2])
	}
	return held
}

// installed is the files routes says are installed.
func (s *server) installed() *Files {
	var answer struct {
		Installed *Files `json:"installed"`
	}
	code, out, said := s.run("", OperationRoutes)
	if err := json.Unmarshal([]byte(out), &answer); code != 0 || err != nil {
		s.t.Fatalf("routes exits %d, printed %q (%v): %s", code, out, err, said)
	}
	return answer.Installed
}

// Files a run installed and never judged are told of by no reading and served
// by no later run: whichever takes the lock first puts back the ones they
// replaced, and they are told of again once Caddy runs them.
func TestFilesNobodyJudgedAreNotServed(t *testing.T) {
	t.Parallel()
	const note = "notes.example.com"
	stood := [3]string{sharing, photos, defaults}
	fresh := issue(t, "new.example.test", now.Add(24*time.Hour))
	for name, c := range map[string]struct {
		change  func(*server)
		deploys bool
		outcome string
		holds   [3]string
		told    bool
	}{
		"asked again":                    {nil, false, SitesRefused, stood, true},
		"a certificate delivered first":  {nil, true, "", stood, true},
		"Caddy stopped by them":          {func(s *server) { s.stopped = true }, false, SitesFailed, stood, false},
		"put back and not loaded either": {func(s *server) { s.breaks["reload"] = "busy" }, false, SitesFailed, stood, false},
		"what they replaced loads no more": {func(s *server) {
			s.sites = photos
			s.cutOff([3]string{moved, photos})
		}, false, SitesApplied, [3]string{reviewed, photos}, true},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newServer(t)
			s.write(SitesName, photos+notes)
			s.running[1], s.sites, s.down, s.must = photos+notes, photos+notes, []string{"8080"}, note
			s.cutOff(stood)
			if c.change != nil {
				c.change(s)
			}
			if held := s.installed(); held != nil {
				t.Errorf("says it holds %v", held)
			}
			var answer SitesAnswer
			var code int
			var said string
			if c.deploys {
				code, _, said = s.run(fresh.bundle(), OperationDeploy)
			} else {
				code, answer, said = s.apply(t.Context(), sitesRequest(Blob([]byte(reviewed)), map[bool]string{false: s.must}[c.outcome == SitesApplied]))
			}
			if code != 0 || answer.Outcome != c.outcome || s.holds() != c.holds || c.told != (s.running == c.holds) {
				t.Errorf("exit %d, answered %+v, holds %v and runs %v: %s", code, answer, s.stands(), s.running, said)
			}
			if held := s.installed(); (held != nil) != c.told || held != nil && *held != named(c.holds) {
				t.Errorf("says it holds %v", held)
			}
		})
	}
}

// cutOff leaves the server as a run does that was cut off before it judged
// the files that replaced these.
func (s *server) cutOff(files [3]string) {
	replaced, _ := json.Marshal(kept(files))
	s.write(CaddyfileName+".replaced", string(replaced))
}

// A site's line takes a name and a port, and imports what stands above it, as
// Caddy 2.11.9 adapts it.
func TestASiteImportsWhatTakesItsNameAndPort(t *testing.T) {
	t.Parallel()
	const site = " {\n\t{args[0]} {\n\t\treverse_proxy 127.0.0.1:{args[1]}\n\t}\n}\n"
	caddyfile := "{\n\tadmin off\n}\n(tailnet) {\n\trespond 403\n}\n(app)" + site + "(sso)" + site + "(Odd)" + site + "\nimport sites.caddy\n(private_ca)" + site + "import private_ca a.example.com 1\n"
	if found := Snippets(caddyfile); !slices.Equal(found, []string{"app", "sso"}) {
		t.Errorf("offers %v", found)
	}
	split, err := Whole("import shared.caddy\n{\n\timport options\n}\n(sso)"+site+"import sites.caddy\nimport health\n",
		[]byte("(options) {\n\tadmin off\n}\n(health) {\n\thttp://127.0.0.1 {\n\t\trespond ok\n\t}\n}\n(app)"+site))
	if found := Snippets(split); err != nil || !slices.Equal(found, []string{"app", "sso"}) {
		t.Errorf("offers %v of the shared file's (%v)", found, err)
	}
	if found := Snippets(strings.ReplaceAll(caddyfile, "import sites.caddy", "")); len(found) != 0 {
		t.Errorf("offers %v where nothing imports a site", found)
	}
}

// A run stopped before Caddy took what it installed is finished by the next
// one, and one stopped after is put back.
func TestAStoppedRunLeavesNothingHalfDone(t *testing.T) {
	t.Parallel()
	s := newServer(t)
	s.running[1] = notes
	if code, answer, said := s.apply(t.Context(), sitesRequest("", "")); code != 0 || answer.Outcome != SitesApplied || s.running[1] != photos {
		t.Errorf("exit %d, answered %+v and runs %v: %s", code, answer, s.running, said)
	}

	s = newServer(t)
	s.caddyfile, s.sites, s.down = newer, photos+notes, []string{"8080"}
	want := s.stands()
	ctx, stop := context.WithCancel(t.Context())
	s.loaded = stop
	if code, answer, said := s.apply(ctx, sitesRequest(Blob([]byte(newer)), "")); answer.Outcome == SitesApplied || !maps.Equal(s.stands(), want) || s.running != [3]string{reviewed, photos} {
		t.Errorf("exit %d, answered %+v, holds %v and runs %v: %s", code, answer, s.stands(), s.running, said)
	}
}

// Files put back that Caddy has yet to run are told of once it does.
func TestFilesPutBackAreHeldOnceCaddyRunsThem(t *testing.T) {
	t.Parallel()
	s := newServer(t)
	s.sites, s.down, s.must = photos+notes, []string{"8080"}, "notes.example.com"
	s.loaded = func() { s.breaks["reload"] = "busy" }
	for _, runs := range []string{photos + notes, photos} {
		_, answer, said := s.apply(t.Context(), sitesRequest("", s.must))
		if held := s.installed(); answer.Outcome == SitesApplied || s.read(s.SitesFile) != photos || s.running[1] != runs || (held != nil) != (runs == photos) {
			t.Errorf("answered %+v, says it holds %v and runs %q: %s", answer, held, s.running[1], said)
		}
		delete(s.breaks, "reload")
		s.loaded = func() {}
	}
}

// Without its own word on where the files are, a request it can read and
// the git host's commit, a run says so and touches nothing.
func TestARunThatReachesNoRulingTouchesNothing(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		change func(*server)
		stdin  string
		says   string
		asks   bool
	}{
		"a source others may write": {func(s *server) { _ = os.Chmod(s.SourceFile, 0o666) }, sitesRequest("", ""), "names no repository", false},
		"a request that names one":  {nil, `{"token":"` + sitesToken + `","repository":"example/other"}`, "Refusing", false},
		"a source of a name alone": {func(s *server) {
			s.write("source.json", `{"repository":"example/apps","folder":"reverse-proxy/example-edge"}`)
		}, sitesRequest("", ""), "https address", false},
		"a source with a login": {func(s *server) {
			s.write("source.json", strings.Replace(s.read(s.SourceFile), "https://", "https://person@", 1))
		}, sitesRequest("", ""), "https address", false},
		"a repository that moved":  {func(s *server) { s.moves = true }, sitesRequest("", ""), "302", true},
		"an authority not trusted": {func(s *server) { s.at(s.trusts, issue(s.t, "other.example.test", time.Now().Add(time.Hour)).chain) }, sitesRequest("", ""), "certificate", false},
		"no such folder": {func(s *server) {
			s.write("source.json", strings.Replace(s.read(s.SourceFile), "example-edge", "another", 1))
		}, sitesRequest("", ""), "reverse-proxy/another/", true},
		"a file too large":            {func(s *server) { s.sites = strings.Repeat("#\n", MaxBody) }, sitesRequest("", ""), "could not read", true},
		"no key file":                 {func(s *server) { _ = os.Remove(s.SSHKeys) }, sitesRequest("", ""), "Put the git host's public key in ", true},
		"a key file others may write": {func(s *server) { _ = os.Chmod(s.SSHKeys, 0o666) }, sitesRequest("", ""), "Put the git host's public key in ", true},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newServer(t)
			s.sites = notes
			if c.change != nil {
				c.change(s)
			}
			want := s.stands()
			code, answer, said := s.apply(t.Context(), c.stdin)
			if code == 0 && answer.Outcome == SitesFailed {
				said = answer.Fault.Said
			}
			if (code == 0) != (answer.Outcome == SitesFailed) || !strings.Contains(said, c.says) || !maps.Equal(s.stands(), want) ||
				slices.ContainsFunc(s.host.Lines(), func(line string) bool { return line != asksState && !strings.HasPrefix(line, "sh -c ") }) || (len(s.asked) != 0) != c.asks {
				t.Errorf("exit %d, asked %v and ran %v: %s", code, s.asked, s.host.Lines(), said)
			}
		})
	}
}

// A commit is loaded for a key root put on the server, of either kind, and for
// no other person's.
func TestOnlyAnAcceptedKeysCommitIsLoaded(t *testing.T) {
	t.Parallel()
	// Short, since gpg's agent listens on a socket in it.
	keys, err := os.MkdirTemp("/tmp", "hq")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(keys) })
	made := newServer(t)
	gpg := func(args ...string) string {
		return made.tool(append([]string{"gpg", "--homedir", keys, "--batch"}, args...)...)
	}
	t.Cleanup(func() { made.tool("gpgconf", "--homedir", keys, "--kill", "all") })
	// git runs one program to sign, which finds the keys here.
	signer := filepath.Join(keys, "signer")
	if err := os.WriteFile(signer, []byte("#!/bin/sh\nexec gpg --homedir "+keys+" \"$@\"\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	pgp := map[string][]string{}
	for _, name := range []string{"host", "person"} {
		gpg("--quiet", "--passphrase", "", "--quick-generate-key", name+"@example.com", "ed25519", "sign", "never")
		pgp[name] = []string{"-c", "gpg.program=" + signer, "-c", "user.signingKey=" + name + "@example.com", "-c", "commit.gpgSign=true"}
	}
	accepted := gpg("--armor", "--export", "host@example.com")

	for name, c := range map[string]struct {
		signs   func(*server) []string
		outcome string
		says    string
	}{
		"the host's SSH key":       {nil, SitesApplied, ""},
		"the host's OpenPGP key":   {func(*server) []string { return pgp["host"] }, SitesApplied, ""},
		"a person's SSH key":       {func(s *server) []string { return s.sshKey(filepath.Join(s.home, "person")) }, SitesRefused, "no key in "},
		"a person's OpenPGP key":   {func(*server) []string { return pgp["person"] }, SitesRefused, "no key in "},
		"none":                     {func(*server) []string { return nil }, SitesRefused, "has no SSH or OpenPGP signature"},
		"one of a kind not set up": {func(s *server) []string { _ = os.Remove(s.PGPKeys); return pgp["host"] }, SitesFailed, "Put the git host's public key in "},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newServer(t)
			s.at(s.PGPKeys, accepted)
			s.sites = photos + notes
			if c.signs != nil {
				s.signing = c.signs(s)
			}
			want, why := s.stands(), ""
			if c.outcome == SitesApplied {
				want[SitesName] = s.sites
			}
			code, answer, said := s.apply(t.Context(), sitesRequest("", ""))
			if answer.Fault != nil {
				why = answer.Fault.Said
			}
			if code != 0 || answer.Commit != s.head || answer.Outcome != c.outcome || !strings.Contains(why, c.says) || (why == "") != (c.says == "") || !maps.Equal(s.stands(), want) {
				t.Errorf("exit %d, answered %+v (%s): %s", code, answer, why, said)
			}
		})
	}
}

// Each line here is one way into the config that the file does not have, or
// one end of a line it may hold.
func TestALineOfSitesIsASiteACommentOrNothing(t *testing.T) {
	t.Parallel()
	for _, line := range []string{
		"# {$HOME}", "import app photos.example.com {$PORT}", "import app photos.example.com unix//run/caddy.sock",
		"import app photos.example.com https://photos:2342", "import app photos.example.com photos:2342",
		"import app photos.example.com 2342/admin", "import app *.example.com 2342", "respond hello",
		"import app * 2342", "import app {$NAME} 2342", "import app :443 2342", "import app homelab:443 2342", "import app http://homelab 2342",
		"import app homelab/admin 2342", "import app homelab,photos.example.com 2342", "import app 192.0.2.10 2342", "import app 2130706433 2342",
		"import app ::1 2342", "import app homelab. 2342", "import app Homelab 2342", "import app ../homelab 2342", "import app (app) 2342", "import app -homelab 2342",
		`import app photos.example.com 2342 \`, "# end\r", " import app photos.example.com 2342", "import app photos.example.com 2342 ",
	} {
		if sites, err := ReadSites([]byte("# first\n" + line + "\n")); err == nil || !strings.HasPrefix(err.Error(), "line 2 ") {
			t.Errorf("%q reads as %v (%v)", line, sites, err)
		}
	}
	sites, err := ReadSites([]byte("#\n# Kept for photos: see \"notes\" [1] \\\n\n" + photos + "#  Asks first\nimport sso a-1.b.example.com 80\nimport private_ca homelab 8081"))
	if want := []Site{{"photos.example.com", "app", "2342", "", 4}, {"a-1.b.example.com", "sso", "80", "Asks first", 6}, {"homelab", "private_ca", "8081", "", 7}}; err != nil || !slices.Equal(sites, want) {
		t.Errorf("reads %v (%v), want %v", sites, err, want)
	}
}

// What a lint asks of a folder is what the receiver asks of its line, and a
// folder without its Caddyfile is none.
func TestAFolderIsJudgedWithoutAServer(t *testing.T) {
	t.Parallel()
	e := newEdge(t)
	above := e.dir
	e.dir = filepath.Join(above, "example-edge")
	if err := os.Mkdir(e.dir, 0o700); err != nil {
		t.Fatal(err)
	}
	e.write(SitesName, photos)
	if code, _, said := e.run("", CheckSites, e.dir); code == 0 || !strings.Contains(said, CaddyfileName) {
		t.Errorf("no Caddyfile exits %d: %s", code, said)
	}
	e.write(CaddyfileName, reviewed)
	for sites, want := range map[string]string{photos: "", photos + "respond hello\n": "line 2 of sites.caddy"} {
		e.write(SitesName, sites)
		if code, out, said := e.run("", CheckSites, e.dir); (code == 0) != (want == "") || out != "" || !strings.Contains(said, want) || len(e.host.Lines()) != 0 {
			t.Errorf("%q exits %d, printed %q: %s", sites, code, out, said)
		}
	}
	e.write(SitesName, photos)
	e.write(CaddyfileName, sharing)
	for _, want := range []string{"line 2 of Caddyfile imports shared.caddy", ""} {
		if code, _, said := e.run("", CheckSites, e.dir); (code == 0) != (want == "") || !strings.Contains(said, want) {
			t.Errorf("importing the shared file exits %d: %s", code, said)
		}
		e.write(filepath.Join("..", SharedName), defaults)
	}
}

// The names asked are those of what Caddy 2.11.9's adapter prints: each one
// named at the port asked, a wildcard's own among them, and by whether it
// forwards.
func TestTheNamesAskedAreThoseCaddyServes(t *testing.T) {
	t.Parallel()
	config := `{"apps":{"http":{"servers":{"srv0":{"listen":["127.0.0.1:443"],"routes":[{"match":[{"host":["photos.example.com"]}],"handle":[{"handler":"subroute","routes":[{"handle":[{"handler":"static_response","status_code":403}],"match":[{"not":[{"remote_ip":{"ranges":["127.0.0.0/8"]}}]}]},{"handle":[{"handler":"reverse_proxy","upstreams":[{"dial":"127.0.0.1:2342"}]}]}]}],"terminal":true},{"match":[{"host":["health.example.com"]}],"handle":[{"handler":"subroute","routes":[{"handle":[{"body":"ok","handler":"static_response"}]}]}],"terminal":true},{"match":[{"host":["homelab"]}],"handle":[{"handler":"subroute","routes":[{"handle":[{"handler":"reverse_proxy","upstreams":[{"dial":"127.0.0.1:81"}]}]}]}],"terminal":true},{"match":[{"host":["*.example.net"]}],"handle":[{"handler":"subroute","routes":[{"group":"group5","handle":[{"handler":"subroute","routes":[{"handle":[{"handler":"reverse_proxy","upstreams":[{"dial":"127.0.0.1:82"}]}]}]}],"match":[{"host":["in.example.net"]}]},{"group":"group5","handle":[{"handler":"subroute","routes":[{"handle":[{"handler":"file_server","hide":["./Caddyfile"]}]}]}]}]}],"terminal":true},{"handle":[{"handler":"subroute","routes":[{"handle":[{"handler":"static_response","status_code":404}]}]}],"terminal":true}],"tls_connection_policies":[{}],"automatic_https":{"disable_certificates":true}},"srv1":{"listen":["127.0.0.1:80"],"routes":[{"match":[{"host":["127.0.0.1"]}],"handle":[{"handler":"subroute","routes":[{"handle":[{"body":"ok","handler":"static_response"}]}]}],"terminal":true}],"automatic_https":{"disable_certificates":true}}}}}}`
	r := Receiver{Port: "443"}
	hosts, err := r.hosts([]byte(config), []Site{{Name: "photos.example.com"}, {Name: "left-out.example.com"}})
	if want := []host{{"photos.example.com", true}, {"left-out.example.com", true}, {"health.example.com", false}, {"homelab", true}, {"in.example.net", true}}; err != nil || !slices.Equal(hosts, want) {
		t.Errorf("asks %v (%v), want %v", hosts, err, want)
	}
}
