package edge

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
)

const (
	sitesToken  = "ghs_QZXJexampletoken"
	reviewed    = "admin localhost:2019\nimport sites.caddy\n"
	newer       = reviewed + "# newer\n"
	moved       = "admin unix//run/caddy.sock\nimport sites.caddy\n"
	photos      = "import app photos.example.com photos:2342\n"
	notes       = "import app notes.example.com 8080\n"
	asksCaddy   = "docker inspect --format {{range .NetworkSettings.Networks}}{{println .IPAddress}}{{end}} caddy"
	firstCommit = "1111111111111111111111111111111111111111"
	nextCommit  = "2222222222222222222222222222222222222222"
)

// server is an edge whose Caddy serves the sites it was last reloaded with,
// and whose repository is held here.
type server struct {
	*edge
	// head, unverified, caddyfile and sites are what GitHub answers, and
	// status its answer to a file.
	head, unverified, caddyfile, sites string
	status                             int
	asked                              []string
	// down is each service that does not answer, by its port.
	down []string
	// breaks is how a caddy command fails, by its name, and mounted what the
	// container reads in place of the installed Caddyfile.
	breaks  map[string]string
	mounted string
	// candidate is the archive tar in the container was handed.
	candidate string
	// loaded is called once Caddy runs a new config.
	loaded func()

	mu      sync.Mutex
	running [2]string
}

func newServer(t *testing.T) *server {
	t.Helper()
	s := &server{edge: newEdge(t), head: nextCommit, caddyfile: reviewed, sites: photos, status: http.StatusOK, breaks: map[string]string{}, loaded: func() {}}
	s.write(CaddyfileName, reviewed)
	s.write(SitesName, photos)
	s.write("source.json", `{"repository":"example/apps","folder":"front-door/example-edge"}`)
	s.running = [2]string{reviewed, photos}
	s.host.Answer = s.program

	served := issue(t, "*.example.com", time.Now().Add(time.Hour))
	certificate, err := tls.X509KeyPair([]byte(served.chain), []byte(served.key))
	if err != nil {
		t.Fatal(err)
	}
	caddy := httptest.NewUnstartedServer(http.HandlerFunc(s.serve))
	caddy.TLS = &tls.Config{Certificates: []tls.Certificate{certificate}, MinVersion: tls.VersionTLS12}
	caddy.StartTLS()
	t.Cleanup(caddy.Close)
	s.Caddyfile, s.SitesFile = filepath.Join(s.dir, CaddyfileName), filepath.Join(s.dir, SitesName)
	s.SourceFile, s.LockFile = filepath.Join(s.dir, "source.json"), filepath.Join(t.TempDir(), "lock")
	s.GitHub, s.Roots, s.SiteWait = s, x509.NewCertPool(), time.Second
	s.Roots.AppendCertsFromPEM([]byte(served.chain))
	_, s.Port, _ = net.SplitHostPort(caddy.Listener.Addr().String())
	return s
}

// RoundTrip is GitHub, in the shapes its REST description gives these reads.
func (s *server) RoundTrip(request *http.Request) (*http.Response, error) {
	s.asked = append(s.asked, request.URL.String())
	if request.Header.Get("Authorization") != "Bearer "+sitesToken {
		s.t.Errorf("asked %s without the token", request.URL)
	}
	status, body := http.StatusOK, ""
	const repository = "https://api.github.com/repos/example/apps"
	switch strings.TrimPrefix(request.URL.String(), repository) {
	case "":
		body = `{"full_name":"example/apps","default_branch":"main"}`
	case "/commits/heads/main?per_page=1":
		body = fmt.Sprintf(`{"sha":%q,"commit":{"message":"m","verification":{"verified":%t,"reason":%q}},"files":[]}`,
			s.head, s.unverified == "", s.unverified)
	case "/contents/front-door/example-edge/Caddyfile?ref=" + s.head:
		status, body = s.status, s.caddyfile
	case "/contents/front-door/example-edge/sites.caddy?ref=" + s.head:
		status, body = s.status, s.sites
	default:
		s.t.Errorf("asked %s", request.URL)
	}
	return &http.Response{StatusCode: status, Header: http.Header{"Location": {"https://api.github.com/repositories/1"}},
		Body: io.NopCloser(strings.NewReader(body)), Request: request}, nil
}

// serve is Caddy answering a site: a service's own answer carries Via, and
// what Caddy says itself does not.
func (s *server) serve(w http.ResponseWriter, request *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	w.Header().Set("Server", "Caddy")
	for line := range strings.Lines(s.running[1]) {
		if words := strings.Fields(line); words[0] == "import" && words[2] == request.Host {
			if slices.ContainsFunc(s.down, func(port string) bool { return strings.HasSuffix(words[3], port) }) {
				w.WriteHeader(http.StatusBadGateway)
				return
			}
			w.Header().Set("Via", "1.1 Caddy")
			// A service that fails on its own is one Caddy reaches.
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
	}
}

func adapted(files [2]string) string {
	config, _ := json.Marshal(files)
	return string(config)
}

func (s *server) program(c hosttest.Call) error {
	switch {
	case c.Is("docker exec -i caddy tar -x -C /tmp"):
		s.candidate = c.Given()
		return nil
	case c.Line == asksCaddy:
		// What docker prints of a container on the machine's own network.
		return c.Says("invalid IP\n")
	case !c.Is("docker exec caddy caddy "):
		s.t.Errorf("ran %s", c.Line)
		return nil
	}
	if said, broken := s.breaks[c.Args[4]]; broken {
		return c.Fails(`{"level":"info","msg":"using config"}` + "\n" + `{"level":"error","msg":"` + said + `"}` + "\n")
	}
	files := [2]string{s.read(s.Caddyfile), s.read(s.SitesFile)}
	if s.mounted != "" {
		files[0] = s.mounted
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	switch line := strings.TrimPrefix(c.Line, "docker exec caddy caddy "); line {
	case "validate --adapter caddyfile --config /tmp/Caddyfile":
	case "adapt --adapter caddyfile --config /tmp/Caddyfile":
		return c.Says(adapted(s.staged()))
	case "adapt --config /etc/caddy/Caddyfile":
		return c.Says(adapted(files))
	case "reload --config /etc/caddy/Caddyfile":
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

// staged is the pair the container was handed.
func (s *server) staged() (files [2]string) {
	archive := tar.NewReader(strings.NewReader(s.candidate))
	for i, name := range []string{CaddyfileName, SitesName} {
		header, err := archive.Next()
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
	if everything := stdout.String() + stderr.String() + strings.Join(s.host.Lines(), "\n"); strings.Contains(everything, "QZXJ") {
		s.t.Errorf("the token shows in %s", everything)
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

func sitesRequest(approved string) string {
	return fmt.Sprintf(`{"token":%q,"approved":%q}`, sitesToken, approved)
}

// What a server ends at is the commit's two files or the two it had, never one
// of each, on disk and in Caddy alike, whatever the commit holds and whatever
// fails.
func TestAServerStandsAtTheCommitOrWhereItStood(t *testing.T) {
	t.Parallel()
	both := []SiteAnswer{{"photos.example.com", true}, {"notes.example.com", true}}
	for name, c := range map[string]struct {
		change   func(*server)
		approved string
		outcome  string
		reason   string
		sites    []SiteAnswer
	}{
		"a new site":             {func(s *server) { s.sites = photos + notes }, "", SitesApplied, "", both},
		"an approved Caddyfile":  {func(s *server) { s.caddyfile, s.sites = newer, photos+notes }, nextCommit, SitesApplied, "", both},
		"one approved elsewhere": {func(s *server) { s.caddyfile = newer }, firstCommit, SitesWait, "waits for approval", nil},
		"an unsigned commit":     {func(s *server) { s.unverified, s.sites = "unsigned", notes }, "", SitesRefused, "unsigned", nil},
		"a name twice":           {func(s *server) { s.sites = photos + notes + photos }, "", SitesRefused, "line 3 of sites.caddy names photos.example.com", nil},
		"what Caddy refuses": {
			func(s *server) { s.sites, s.breaks["validate"] = notes, "no snippet app" },
			"", SitesRefused, "caddy validate: no snippet app", nil,
		},
		"an admin endpoint moved": {func(s *server) { s.caddyfile = moved }, nextCommit, SitesRefused, "caddy reload", nil},
		"another file mounted": {
			func(s *server) { s.caddyfile, s.mounted = newer, reviewed },
			nextCommit, SitesRefused, "does not read the installed files", nil,
		},
		"a new site that is down": {
			func(s *server) { s.sites, s.down = photos+notes, []string{"8080"} },
			"", SitesRefused, "from notes.example.com", []SiteAnswer{{"photos.example.com", true}, {"notes.example.com", false}},
		},
		"a site moved to where nothing answers, its Caddyfile with it": {
			func(s *server) {
				s.caddyfile, s.sites, s.down = newer, "import app photos.example.com 9999\n", []string{"9999"}
			},
			nextCommit, SitesRefused, "from photos.example.com", []SiteAnswer{{"photos.example.com", false}},
		},
		"a site that was down already": {
			func(s *server) { s.sites, s.down = photos+notes, []string{"2342"} },
			"", SitesApplied, "", []SiteAnswer{{"photos.example.com", false}, {"notes.example.com", true}},
		},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newServer(t)
			c.change(s)
			want := s.stands()
			if c.outcome == SitesApplied {
				want[CaddyfileName], want[SitesName] = s.caddyfile, s.sites
			}
			runs := [2]string{want[CaddyfileName], want[SitesName]}
			// Asked again it ends the same, and changes nothing more.
			for range 2 {
				code, answer, said := s.apply(t.Context(), sitesRequest(c.approved))
				if code != 0 || answer.Commit != nextCommit || answer.Outcome != c.outcome || !slices.Equal(answer.Sites, c.sites) ||
					!strings.Contains(answer.Reason, c.reason) || (answer.Reason == "") != (c.outcome == SitesApplied) {
					t.Fatalf("exit %d, answered %+v: %s", code, answer, said)
				}
				if !maps.Equal(s.stands(), want) || s.running != runs {
					t.Fatalf("holds %v and runs %v, want %v", s.stands(), s.running, want)
				}
			}
		})
	}
}

// A run stopped before Caddy took what it installed is finished by the next
// one, and one stopped after is put back.
func TestAStoppedRunLeavesNothingHalfDone(t *testing.T) {
	t.Parallel()
	s := newServer(t)
	s.running[1] = notes
	if code, answer, said := s.apply(t.Context(), sitesRequest("")); code != 0 || answer.Outcome != SitesApplied || s.running[1] != photos {
		t.Errorf("exit %d, answered %+v and runs %v: %s", code, answer, s.running, said)
	}

	s = newServer(t)
	s.caddyfile, s.sites, s.down = newer, photos+notes, []string{"8080"}
	want := s.stands()
	ctx, stop := context.WithCancel(t.Context())
	s.loaded = stop
	if code, answer, said := s.apply(ctx, sitesRequest(nextCommit)); answer.Outcome == SitesApplied || !maps.Equal(s.stands(), want) || s.running != [2]string{reviewed, photos} {
		t.Errorf("exit %d, answered %+v, holds %v and runs %v: %s", code, answer, s.stands(), s.running, said)
	}
}

// Without its own word on where the files are, a request it can read and
// GitHub's answer, a run says so and touches nothing.
func TestARunThatReachesNoRulingTouchesNothing(t *testing.T) {
	t.Parallel()
	for name, c := range map[string]struct {
		change func(*server)
		stdin  string
		says   string
		asks   bool
	}{
		"a source others may write": {func(s *server) { _ = os.Chmod(s.SourceFile, 0o666) }, sitesRequest(""), "names no repository", false},
		"a request that names one":  {nil, `{"token":"` + sitesToken + `","repository":"example/other"}`, "Refusing", false},
		"a file that moved":         {func(s *server) { s.status = http.StatusFound }, sitesRequest(""), "GitHub answered 302", true},
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := newServer(t)
			s.sites = notes
			if c.change != nil {
				c.change(s)
			}
			want := s.stands()
			code, _, said := s.apply(t.Context(), c.stdin)
			if code == 0 || !strings.Contains(said, c.says) || !maps.Equal(s.stands(), want) || len(s.host.Lines()) != 0 || (len(s.asked) != 0) != c.asks {
				t.Errorf("exit %d, asked %v and ran %v: %s", code, s.asked, s.host.Lines(), said)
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
		"import app photos.example.com https://photos:2342", "import app photos.example.com 10.0.0.1:2342",
		"import app photos.example.com photos:2342/admin", "import app *.example.com 2342", "respond hello",
		`import app photos.example.com 2342 \`, "# end\r", " import app photos.example.com 2342", "import app photos.example.com 2342 ",
	} {
		if sites, err := ReadSites([]byte("# first\n" + line + "\n")); err == nil || !strings.HasPrefix(err.Error(), "line 2 ") {
			t.Errorf("%q reads as %v (%v)", line, sites, err)
		}
	}
	sites, err := ReadSites([]byte("#\n# Kept for photos: see \"notes\" [1] \\\n\n" + photos + "import signed_in a-1.b.example.com 80"))
	if want := []Site{{"photos.example.com", strings.TrimSpace(photos)}, {"a-1.b.example.com", "import signed_in a-1.b.example.com 80"}}; err != nil || !slices.Equal(sites, want) {
		t.Errorf("reads %v (%v), want %v", sites, err, want)
	}
}
