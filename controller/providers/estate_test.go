package providers

import (
	"bytes"
	"cmp"
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// estateJSON is what every provider answers, in the shape its own API
// documents, by the request asked of it: a method and an address, an SSH
// operation or a command.
//
//go:embed testdata/estate.json
var estateJSON []byte

var estateAnswers = sync.OnceValue(func() replies {
	var said replies
	if err := json.Unmarshal([]byte(certificates().Replace(string(estateJSON))), &said); err != nil {
		panic(err)
	}
	e := estate{answers: replies{}}
	e.say(said)
	return e.answers
})

// estate is one installation with a connection of every provider, each
// answering in-process whatever its kinds and its probe ask. Every way out of
// the controller comes through reply, so a walk can see each request a reader
// makes and answer any one of them badly.
type estate struct {
	t       *testing.T
	answers replies
	// left is what GitHub says the App's installation has left of its hour.
	left int
	env  runtime.Environment
	held runtime.Connections
	// declared is what HQ tells the controller at the start of a run.
	declared runtime.ControllerRegistry
	// plan is what HQ has a sweep read by.
	plan runtime.SweepPlan
	// refuse is which requests are answered 403.
	refuse func(asked) bool
	// live answers a request in place of the estate, where it does.
	live func(asked) (given answered, held bool, err error)
	// paged has a list say it has more pages than the estate gives it.
	paged func(request string, given []byte) []byte

	mu    sync.Mutex
	asked []asked
	given map[string][]byte
	fault *fault
}

// replies is what is answered, by the request asked: with its query, or
// without it for an answer that is the same whatever is asked of it.
type replies map[string]json.RawMessage

// answered is an answer that is more than a 200 and its body.
type answered struct {
	Status  int               `json:"$status"`
	Headers map[string]string `json:"$headers"`
	Body    json.RawMessage   `json:"$body"`
	// Then replaces answers once this one is given, as a write changes later reads.
	Then replies `json:"$then"`
}

// asked is one request the estate was asked: its name, what it sent, the
// credential it came with, and what holds it: the version a conditional write
// names, or the grant of the GitHub token it is made under. spent is what the
// App's installation has spent once it is answered.
type asked struct {
	request, sent, credential, holds string
	spent                            int
}

func (a asked) String() string { return fmt.Sprintf("%s %.90q", a.request, a.sent) }

// fault is one request answered badly: with a status, with a body, or, with
// neither, not at all.
type fault struct {
	request string
	status  int
	body    []byte
}

// neverSaid is each secret the estate's own answers hold: a password, a
// variable. What a reading says never holds it.
const neverSaid = "never-said"

// refusedRef begins the name of a connection every request is refused to.
const refusedRef = "a-refused-"

// estateMachine is the machine the estate's controller runs on.
const estateMachine = "hq-node"

// stagedPath is the directory a command is handed files in, new for each.
var stagedPath = regexp.MustCompile(`/[^\s=]*hq-tls-[^/\s]+`)

// draftedBranch is a branch Forgejo is asked for, named anew each time.
var draftedBranch = regexp.MustCompile(`(hq/sites/asked)-[a-z2-7]{8}\b`)

// composedCommit is the commit of its one extension that the estate runs.
const composedCommit = "1111111111111111111111111111111111111111"

// estateNow is when every reading of the estate is taken.
var estateNow = time.Unix(1_900_000_000, 0)

// githubKey is the key every estate's GitHub App signs with. GitHub is not
// asked to check it, so the smallest RSA key that signs a SHA-256 digest will
// do, which main_test.go has Go allow.
var githubKey = sync.OnceValue(func() *rsa.PrivateKey {
	key, err := rsa.GenerateKey(rand.Reader, 512)
	if err != nil {
		panic(err)
	}
	return key
})

// githubReset is when the installation's hour starts over, twenty minutes on.
const githubReset = 1_900_001_200

// directory is a directory holding these files, which no test writes to: one
// for the whole run, however many estates read it.
func directory(t *testing.T, files map[string]string) string {
	t.Helper()
	dir := filepath.Join(os.TempDir(), fmt.Sprintf("%x", sha256.Sum256(fmt.Append(nil, files))))
	directories.Lock()
	defer directories.Unlock()
	if _, err := os.Stat(dir); err == nil {
		return dir
	}
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	for name, body := range files {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o400); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

var directories sync.Mutex

// appKeys is the GitHub App's key as the renderer writes it, and one that does
// not read.
var appKeys = sync.OnceValue(func() map[string]string {
	public, err := ssh.NewPublicKey(&githubKey().PublicKey)
	if err != nil {
		panic(err)
	}
	der, err := x509.MarshalPKCS8PrivateKey(githubKey())
	if err != nil {
		panic(err)
	}
	return map[string]string{"hq-app.key": string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der})),
		"hq-app.key.pub": string(ssh.MarshalAuthorizedKey(public)), "other.key": "not a key"}
})

func newEstate(t *testing.T, over ...replies) *estate {
	t.Helper()
	e := &estate{t: t, left: 4000, given: map[string][]byte{}, answers: maps.Clone(estateAnswers()), refuse: func(ask asked) bool { return strings.Contains(ask.request, refusedRef) }}
	for _, said := range over {
		e.say(said)
	}

	r2Estates.Store(e.r2KeyID(), e)
	t.Cleanup(func() { r2Estates.Delete(e.r2KeyID()) })

	// What root read, one record each unless the estate says; null where this
	// host has none.
	held := map[string]string{}
	for _, reading := range host.Readings {
		held[string(reading.Kind)+".json"] = `{"records":[{}],"refused":""}`
	}
	for request, document := range e.answers {
		if kind, said := strings.CutPrefix(request, "held "); said {
			held[kind+".json"] = string(document)
		}
	}
	maps.DeleteFunc(held, func(_, document string) bool { return document == "null" })
	out := t.TempDir()
	e.env = runtime.Environment{SSHDir: directory(t, appKeys()), Held: directory(t, held), Out: out,
		ACMEDir: filepath.Join(out, "acme"), ClientKey: "file", ID: estateMachine, SourceRepository: "example/app", Image: "ghcr.io/example/app:v1"}
	e.held = e.connections()
	e.declared = runtime.ControllerRegistry{
		LoggingIn:  []runtime.ResourceKind{runtime.ResourceKindCaddyRoute, runtime.ResourceKindCaddyServer, runtime.ResourceKindHostPerimeter, runtime.ResourceKindHostEdgeReboot},
		Extensions: []runtime.AdmittedExtension{{Plugin: "ext", SourceRepository: "example/ext", SourceCommit: composedCommit}},
	}
	e.plan = runtime.SweepPlan{
		OptedIn:           []string{"example/app"},
		CalendarFeeds:     runtime.CalendarFeedsPlan{Feeds: []runtime.CalendarFeed{{Key: "feed-school", Address: "sealed"}}},
		GithubProfiles:    runtime.GitHubProfilePlan{Accounts: []string{"example"}},
		DependencyUpdates: runtime.DependencyUpdatesPlan{Due: true, Owners: []runtime.DependencyUpdatesOwner{{Owner: "example", Repositories: []string{"example/app"}}}},
	}
	// The certificate an earlier renewal saved, where the estate says one.
	if saved := []string(nil); e.answers["lineage a"] != nil {
		if err := errors.Join(json.Unmarshal(e.answers["lineage a"], &saved), saveLineage(filepath.Join(e.env.ACMEDir, "certificate", "a"), []byte(saved[0]), []byte(saved[1]))); err != nil {
			t.Fatal(err)
		}
	}
	return e
}

// r2Estates is each estate by the access key its R2 connection signs with.
var r2Estates sync.Map

func (e *estate) r2KeyID() string { return fmt.Sprintf("example-access-key-id-%p", e) }

// r2Server is R2 for every estate: a server of its own, since the controller
// reaches a bucket over its own TLS and holds no other client to it.
var r2Server = sync.OnceValue(func() *httptest.Server {
	return httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		credential := req.Header.Get("Authorization")
		key, _, _ := strings.Cut(strings.TrimPrefix(credential, "AWS4-HMAC-SHA256 Credential="), "/")
		held, _ := r2Estates.Load(key)
		e := held.(*estate)
		sent, _ := io.ReadAll(req.Body)
		if digest := sha256.Sum256(sent); req.Header.Get("X-Amz-Content-Sha256") != hex.EncodeToString(digest[:]) {
			e.t.Errorf("%s was not signed over what it sent", req.URL)
		}
		answer, err := e.answer(asked{request: named(req.Method + " r2.example.com" + req.URL.RequestURI()), sent: string(sent),
			credential: credential, holds: req.Header.Get("If-None-Match")})
		if err != nil {
			panic(http.ErrAbortHandler)
		}
		w.WriteHeader(answer.Status)
		_, _ = w.Write(answer.Body)
	}))
})

// say has the estate answer as said from now on.
func (e *estate) say(said replies) {
	for request, answer := range said {
		e.answers[named(request)] = answer
	}
}

// connections is a connection of every provider, by the provider's name.
func (e *estate) connections() runtime.Connections {
	return supplied(
		loginConnection(runtime.ConnectionProviderAdGuard, "adguard", "https://adguard.example.com", "operator", "synthetic"),
		apiTokenConnection(runtime.ConnectionProviderPortainer, "portainer", "https://portainer.example.com", "synthetic"),
		apiTokenConnection(runtime.ConnectionProviderCloudflareAPI, "cloudflare", "https://cloudflare.example.com", "synthetic"),
		oauthConnection(runtime.ConnectionProviderTailscale, "tailnet", "client-id", "synthetic"),
		connections.Connection{Ref: "hq-app", Provider: string(runtime.ConnectionProviderGitHubApp), GitHubApp: &connections.GitHubApp{
			AppID: "12345", SigningKey: "synthetic", ClientSecret: secret.New(neverSaid + "-client")}},
		serviceAccountConnection("vault", "synthetic"),
		sshConnection("edge", connections.SSHTransport{Host: "192.0.2.9", User: "hq", Port: "7722", HostKey: "ssh-ed25519 AAAA", Role: caddyRole}),
		sshConnection("hq", connections.SSHTransport{Host: "192.0.2.8", User: "hq", Port: "7722", HostKey: "ssh-ed25519 AAAA"}),
		connections.Connection{Ref: "git", Provider: string(runtime.ConnectionProviderForgejo), Manages: true, GitRepository: &connections.GitRepository{
			URL: "https://git.example.com", Repository: "operator/servers", ReadToken: secret.New(neverSaid + "-read"), WriteToken: secret.New(neverSaid + "-write")}},
		connections.Connection{Ref: "r2", Provider: string(runtime.ConnectionProviderR2),
			S3Bucket: &connections.S3Bucket{URL: r2Server().URL, Bucket: r2Name, AccessKeyID: e.r2KeyID(), SecretAccessKey: secret.New(r2SecretKey)}},
	)
}

// controller is the estate's controller as a run starts it, with nothing read.
func (e *estate) controller() *Controller {
	roots := x509.NewCertPool()
	roots.AddCert(r2Server().Certificate())
	r := New(e.env, e.held, &runtime.HTTPClient{Transport: e, Timeout: time.Minute}, roots)
	r.Now = func() time.Time { return estateNow }
	r.Resolve = func(context.Context, string) (string, error) { return "192.0.2.100", nil }
	r.Commands = &Commands{Env: e.env, Supplied: e.held,
		Exec: func(_ context.Context, command []string, stdin []byte, _ []string) ([]byte, []byte, int, error) {
			return e.ran(strings.Join(append([]string{filepath.Base(command[0])}, command[1:]...), " "), stdin)
		},
		Remote: func(_ context.Context, ref, operation string, stdin []byte) ([]byte, []byte, int, error) {
			return e.ran("ssh "+ref+" "+operation, stdin)
		}}
	r.Dial = func(_ context.Context, _ string, port int) bool { return port == 8080 }
	r.Opener = fakeOpener{
		"sealed|feed-school|" + calendarAddressSlot:  "https://feeds.example.com/a.ics",
		"sealed|github-account-7|" + githubGrantSlot: `{"access": "ghu_000000000000000000000000000001", "refresh": "ghr_000000000000000000000000000001", "expires": "2999-01-01T00:00:00Z"}`,
	}
	r.FeedFetch = func(_ context.Context, address string, _ int64) ([]byte, error) { return e.fetched(address) }
	r.Picture = func(_ context.Context, address string, _ int) (string, []byte, error) {
		body, err := e.fetched(address)
		return "image/gif", body, err
	}
	r.Units, r.TLS = e, e
	return NewController(r, e.declared)
}

// plans is what HQ plans, over what the estate starts with.
func (e *estate) plans(plan json.RawMessage) {
	if plan != nil {
		if err := json.Unmarshal(plan, &e.plan); err != nil {
			e.t.Fatal(err)
		}
	}
}

// read is one kind as a sweep of its own reports it.
func (e *estate) read(kind runtime.ResourceKind) runtime.KindReport {
	c := e.controller()
	if c.readers[string(kind)] == nil {
		e.t.Fatalf("nothing reads %s", kind)
	}
	return e.readOn(c, kind)
}

// readOn is one kind as a sweep of c's reports it.
func (e *estate) readOn(c *Controller, kind runtime.ResourceKind) runtime.KindReport {
	sweep, done := c.BeginSnapshot(e.t.Context(), e.plan)
	defer done()
	return c.readKind(sweep, c.readers[string(kind)])
}

// probed is what a provider's probe finds, as a reading reports it.
func (e *estate) probed(provider string) runtime.KindReport {
	c := e.controller()
	return c.readKind(e.t.Context(), func(ctx context.Context) ([]any, error) {
		found, err := c.probes[runtime.ConnectionProvider(provider)](ctx, "")
		return []any{found}, err
	})
}

// answer is what a request is answered: the estate's answer, or its fault.
func (e *estate) answer(ask asked) (answered, error) {
	if e.live != nil {
		if given, held, err := e.live(ask); held {
			return given, err
		}
	}
	return e.reply(ask, func() answered {
		bare, _, _ := strings.Cut(ask.request, "?")
		e.mu.Lock()
		defer e.mu.Unlock()
		body, ok := e.answers[ask.request]
		if !ok {
			body, ok = e.answers[bare]
		}
		if !ok {
			body, ok = e.computed(ask)
		}
		if e.refuse(ask) {
			return answered{Status: http.StatusForbidden}
		}
		if !ok {
			e.t.Errorf("the estate has no answer for %q", ask.request)
			return answered{Status: http.StatusNotFound, Body: []byte(`{}`)}
		}
		given := answered{Body: body}
		if bytes.HasPrefix(body, []byte(`{"$`)) {
			given.Body = nil
			if err := json.Unmarshal(body, &given); err != nil {
				e.t.Errorf("the answer for %q: %v", ask.request, err)
			}
			e.say(given.Then)
		}
		given.Status = cmp.Or(given.Status, http.StatusOK)
		if text := ""; bytes.HasPrefix(given.Body, []byte(`"`)) && json.Unmarshal(given.Body, &text) == nil {
			given.Body = []byte(text)
		}
		if e.paged != nil {
			given.Body = e.paged(ask.request, given.Body)
		}
		return given
	})
}

func (e *estate) reply(ask asked, good func() answered) (answered, error) {
	e.mu.Lock()
	if ask.spent = e.spending(); ask.spends() {
		ask.spent++
	}
	e.asked = append(e.asked, ask)
	bad := e.fault
	e.mu.Unlock()
	if bad == nil || bad.request != ask.request {
		given := good()
		e.mu.Lock()
		e.given[ask.request] = given.Body
		e.mu.Unlock()
		return given, nil
	}
	switch {
	case bad.body != nil:
		return answered{Status: http.StatusOK, Body: bad.body}, nil
	case bad.status != 0:
		return answered{Status: bad.status, Body: []byte("refused")}, nil
	}
	return answered{}, errors.New("connection refused")
}

// githubToken begins each installation token GitHub mints here. The grant it
// was asked for follows, so every request says what its token holds.
const githubToken = "minted."

// computed is what GitHub answers from the request itself: a token holding the
// grant asked for, the state of each repository a change query names, and no
// annotation of a check run the estate says nothing of.
func (e *estate) computed(ask asked) (json.RawMessage, bool) {
	at, query, _ := strings.Cut(ask.request, "?")
	switch {
	case strings.HasPrefix(at, "POST api.github.com/app/installations/"):
		token, _ := json.Marshal(githubToken + ask.sent)
		return fmt.Appendf(nil, `{"$status":201,"$body":{"token":%s,"expires_at":"2030-01-01T00:00:00Z"}}`, token), true
	case strings.HasPrefix(at, "TLS "):
		return []byte(`{"$status":503}`), true // a name no certificate is said of
	case at == "GET api.github.com/rate_limit":
		left := e.left - e.spending()
		core := fmt.Sprintf(`{"limit":5000,"remaining":%d,"reset":%d,"used":%d}`, left, githubReset, 5000-left)
		return []byte(`{"resources":{"core":` + core + `},"rate":` + core + `}`), true
	case strings.HasPrefix(query, "b0=") || strings.HasPrefix(query, "compose="):
		return e.files(ask), true
	case at == "POST api.github.com/graphql":
		asked, _ := url.ParseQuery(query)
		data := replies{}
		for name := range asked {
			if index, repository := strings.CutPrefix(name, "n"); repository && name != "name" {
				data["r"+index] = e.answers["state of "+asked.Get("owner")+"/"+asked.Get(name)]
				if data["r"+index] == nil {
					data["r"+index] = e.answers["state of a repository"]
				}
			}
		}
		body, err := json.Marshal(map[string]any{"data": data})
		return body, err == nil && len(data) > 0
	}
	return []byte("[]"), strings.HasPrefix(at, "GET api.github.com/") && strings.HasSuffix(at, "/annotations")
}

// files is what GitHub answers of the files the estate holds, each under
// "file COMMIT:PATH": the ones a query names, or every one of a folder.
func (e *estate) files(ask asked) json.RawMessage {
	var query struct{ Variables map[string]any }
	_ = json.Unmarshal([]byte(ask.sent), &query)
	blob := func(name string) Object {
		var text *string
		if _ = json.Unmarshal(e.answers["file "+name], &text); text == nil {
			return nil
		}
		return Object{"oid": edge.Blob([]byte(*text)), "text": text, "isTruncated": false}
	}
	repository, folders, order := Object{}, map[string][]any{}, []any{}
	folder, _ := query.Variables["compose"].(string)
	for _, name := range sortedKeys(e.answers) {
		if under, held := strings.CutPrefix(name, "file "+folder+"/"); held && folder != "" && string(e.answers[name]) != "null" {
			app, file, _ := strings.Cut(under, "/")
			object := any(Object{}) // A folder deeper than the query asks.
			if file, _, deeper := strings.Cut(file, "/"); !deeper {
				object = blob(folder + "/" + app + "/" + file)
			}
			folders[app] = append(folders[app], Object{"name": path.Base(file), "object": object})
		}
	}
	for _, app := range sortedKeys(folders) {
		order = append(order, Object{"name": app, "object": Object{"entries": folders[app]}})
	}
	repository["compose"] = Object{"entries": order}
	for variable, name := range query.Variables {
		if index, asked := strings.CutPrefix(variable, "b"); asked {
			repository["b"+index] = blob(name.(string))
		}
	}
	body, _ := json.Marshal(Object{"data": Object{"repository": repository}})
	return body
}

// spends is whether a request spends of the App's installation: every
// one GitHub answers under its token but the allowance's own.
func (a asked) spends() bool {
	return strings.Contains(a.request, " api.github.com/") && strings.HasPrefix(a.credential, "Bearer "+githubToken) &&
		!strings.HasSuffix(a.request, "/rate_limit") && !strings.Contains(a.request, "/graphql")
}

// spent is what GitHub counts against the App's installation so far.
func (e *estate) spent() int {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.spending()
}

func (e *estate) spending() int {
	if len(e.asked) == 0 {
		return 0
	}
	return e.asked[len(e.asked)-1].spent
}

// queries matches each request that is no GET and asks a query.
var queries = regexp.MustCompile(`/graphql\?|/analytics_engine/sql$|\?SELECT`)

// credentials is each one sent so far and found struck out.
var credentials sync.Map

// RoundTrip answers an API as reply says.
func (e *estate) RoundTrip(req *http.Request) (*http.Response, error) {
	var sent []byte
	if req.Body != nil {
		sent, _ = io.ReadAll(req.Body)
		_ = req.Body.Close()
	}
	if commit := committedInput(sent); req.URL.Path == "/graphql" && commit != nil {
		req = req.Clone(req.Context())
		req.URL.Path, sent = graphQLCommit, commit
	}
	drafted := func(said string) string { return draftedBranch.ReplaceAllString(said, "$1-new") }
	ask := asked{request: drafted(requestName(req, sent)), sent: drafted(string(sent)), credential: req.Header.Get("Authorization"), holds: req.Header.Get("If-Match")}
	// A query says it only reads, so a failed one is asked again; a write
	// never does, since it would be sent twice.
	if _, marked := req.Header[runtime.OnlyReads]; marked != queries.MatchString(ask.request) {
		e.t.Errorf("%s is marked as only reading: %t", ask.request, marked)
	}
	// What this process reports and logs has every secret it learned struck out.
	if _, struck := credentials.LoadOrStore(ask.credential, true); !struck {
		if _, credential, sent := strings.Cut(ask.credential, " "); sent && strings.Contains(mask.Text("refused "+credential), credential) {
			e.t.Errorf("%s was sent a credential no report strikes out", ask.request)
		}
	}
	header := http.Header{"Content-Type": {"application/json"}}
	if grant, minted := strings.CutPrefix(ask.credential, "Bearer "+githubToken); minted {
		ask.holds = grant
		resource := "core"
		if strings.Contains(ask.request, "/graphql") {
			resource = "graphql"
		}
		header.Set("X-RateLimit-Resource", resource)
		header.Set("X-RateLimit-Remaining", strconv.Itoa(e.left-e.spent()))
		header.Set("X-RateLimit-Reset", strconv.Itoa(githubReset))
	}
	given, err := e.answer(ask)
	if err != nil {
		return nil, err
	}
	for name, value := range given.Headers {
		header.Set(name, value)
	}
	return &http.Response{StatusCode: given.Status, Header: header, Body: io.NopCloser(bytes.NewReader(given.Body)), ContentLength: int64(len(given.Body)), Request: req}, nil
}

// graphQLCommit names the one mutation HQ sends, which its address does not
// tell from a query, and committedInput is what it is sent.
const graphQLCommit = "/graphql/createCommitOnBranch"

func committedInput(sent []byte) json.RawMessage {
	var query struct {
		Variables struct {
			Input json.RawMessage
		}
	}
	_ = json.Unmarshal(sent, &query)
	return query.Variables.Input
}

// named is a request by its one name, however its address escapes it or its
// query is ordered.
func named(request string) string {
	at, query, queried := strings.Cut(request, "?")
	if plain, err := url.PathUnescape(at); err == nil {
		at = plain
	}
	if asked, err := url.ParseQuery(query); queried && err == nil {
		at += "?" + asked.Encode()
	}
	return at
}

// requestName names a request by what tells it from another of its path: its
// query, and what a query it posts asks, the repository GitHub is asked of,
// GraphQL's variables or the start of a D1 statement.
func requestName(req *http.Request, sent []byte) string {
	name := req.Method + " " + req.URL.Host + req.URL.RequestURI()
	var query struct {
		Variables map[string]any
		SQL       string
	}
	switch path.Base(req.URL.Path) {
	case "graphql":
		_ = json.Unmarshal(sent, &query)
		repository := fmt.Sprintf("%v/%v", query.Variables["owner"], query.Variables["name"])
		switch {
		case query.Variables["workflows"] != nil:
			return named(name + "?pins=" + repository)
		case query.Variables["pulls"] != nil:
			return named(name + "?pulls=" + repository)
		case query.Variables["main_0_0"] != nil:
			return named(name + "?files=" + repository)
		case query.Variables["production"] != nil:
			return named(name + "?deployments=" + repository)
		case query.Variables["compose"] != nil:
			return named(name + "?compose=" + repository)
		case query.Variables["kept"] != nil:
			return named(name + "?history=" + repository)
		}
		asked := url.Values{}
		for variable, value := range query.Variables {
			asked.Set(variable, fmt.Sprint(value))
		}
		name += "?" + asked.Encode()
	case "query":
		_ = json.Unmarshal(sent, &query)
		name += "?" + strings.Join(strings.Fields(query.SQL)[:2], " ")
	}
	return named(name)
}

// ran is a command's answer: a refused or unanswered one exits as SSH and op do.
func (e *estate) ran(command string, stdin []byte) ([]byte, []byte, int, error) {
	given, err := e.answer(asked{request: stagedPath.ReplaceAllString(command, "<staged>"), sent: string(stdin)})
	if err != nil {
		return nil, []byte(err.Error()), 255, nil
	}
	switch {
	case given.Status == http.StatusOK:
		return given.Body, nil, 0, nil
	case given.Status < 256: // the exit code an answer gives it
		return nil, given.Body, given.Status, nil
	}
	return nil, []byte("refused"), 1, nil
}

// Reaches is whether the estate's units are asked for on a machine: only on
// the controller's own.
func (e *estate) Reaches(machine string) bool { return machine == estateMachine }

// Peer is the leaf an address serves for a name, from the chain the estate answers.
func (e *estate) Peer(_ context.Context, domain, address string) (*x509.Certificate, error) {
	given, err := e.answer(asked{request: "TLS " + address + " " + domain})
	if err != nil || given.Status != http.StatusOK {
		return nil, &tlsReadError{reason: "connection refused"}
	}
	return edge.FirstCertificate(given.Body)
}

// Act asks the machine's systemd for verb on a unit.
func (e *estate) Act(_ context.Context, machine, verb, name string) error {
	given, err := e.answer(asked{request: strings.Join([]string{"unit", machine, verb, name}, " ")})
	if err == nil && given.Status != http.StatusOK {
		err = runtime.HTTPRefusal(given.Status)
	}
	return err
}

// fetched is a public address's answer, its failure as the fetchers say it.
func (e *estate) fetched(address string) ([]byte, error) {
	at, err := url.Parse(address)
	if err != nil {
		return nil, err
	}
	given, err := e.answer(asked{request: named("GET " + at.Host + at.RequestURI())})
	if err != nil {
		return nil, &ProviderError{Message: "no answer", Failure: runtime.FailureClassNetwork, Err: err}
	}
	if given.Status != http.StatusOK {
		return nil, runtime.HTTPRefusal(given.Status)
	}
	return given.Body, nil
}

// requests is the name of each request asked, in order.
func (e *estate) requests() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	names := []string{}
	for _, ask := range e.asked {
		names = append(names, ask.request)
	}
	return names
}

// subject is one thing the controller reads of a provider: a kind, or a probe
// of a connection.
type subject struct {
	name string
	read func(context.Context, *Controller) (any, error)
	// tally is a count of what the sweep's own requests did, which a request
	// answered badly rightly changes.
	tally bool
}

// reading is what one read of a subject came to: its records as HQ is sent
// them, or why there are none, and the parts of it refused.
type reading struct {
	sent    []byte
	refused []runtime.RefusedPart
	err     error
}

func (r reading) said() (value any) {
	_ = json.Unmarshal(r.sent, &value)
	return value
}

// groups is every kind the registry reads, by its provider and in the turn it
// is read, and every connection it probes, each on its own. A provider with a
// probe and no connection here is a group that reads nothing.
func (e *estate) groups() map[string][]subject {
	c := e.controller()
	found := map[string][]subject{}
	kinds := slices.SortedFunc(maps.Keys(c.readers), func(a, b string) int {
		return cmp.Or(cmp.Compare(c.turns[a], c.turns[b]), strings.Compare(a, b))
	})
	for _, kind := range kinds {
		vendor, _, _ := strings.Cut(kind, ".")
		found[vendor] = append(found[vendor], subject{kind, func(ctx context.Context, c *Controller) (any, error) {
			records, err := c.readers[kind](ctx)
			if errors.Is(err, errCarried) {
				return nil, nil
			}
			return records, err
		}, c.turns[kind] == readTally})
	}
	for provider := range c.probes {
		found["probe "+string(provider)] = []subject{{"its probe", func(context.Context, *Controller) (any, error) { return nil, nil }, false}}
	}
	for _, connection := range c.Supplied.All() {
		provider := runtime.ConnectionProvider(connection.Provider)
		name := "probe " + connection.Provider
		found[name] = []subject{{name, func(ctx context.Context, c *Controller) (any, error) {
			if probe := c.probes[provider]; probe != nil {
				return probe(ctx, connection.Ref)
			}
			return c.probeSSH(ctx, connection.Ref)
		}, false}}
	}
	return found
}

// sweep reads a group's subjects in one sweep of a controller that has read
// nothing yet, with one request answered badly when bad is given.
func (e *estate) sweep(group []subject, bad *fault) map[string]reading {
	e.t.Helper()
	e.mu.Lock()
	e.asked, e.fault = nil, bad
	e.mu.Unlock()
	c := e.controller()
	ctx, done := c.BeginSnapshot(e.t.Context(), e.plan)
	defer done()
	found := map[string]reading{}
	for _, s := range group {
		ledger := &refusals{}
		said, err := s.read(context.WithValue(ctx, refusalKey{}, ledger), c)
		sent, encoding := json.Marshal(said)
		if encoding != nil {
			e.t.Fatal(encoding)
		}
		if bytes.Contains(sent, []byte(neverSaid)) || strings.Contains(fmt.Sprint(err, ledger.entries), neverSaid) {
			e.t.Errorf("%s says a secret its provider answers: %s, %v", s.name, sent, err)
		}
		found[s.name] = reading{sent, ledger.entries, err}
	}
	return found
}

// spoiled is one fault of a request, in words, and the classes it may be said
// as; none is any.
type spoiled struct {
	how     string
	fault   fault
	classes []runtime.FailureClass
}

// answeredBadly sweeps each provider once for every fault of each request its
// sweep asks, and fails where a kind or a probe reads one as an answer. One
// the estate gives nothing of fails, so a provider or a kind added later is
// held once its answers are in the estate. It answers, once its tests have
// ended, every part that was refused while the rest of its kind still read.
func answeredBadly(t *testing.T, faults func(request string, answer []byte) []spoiled) *sync.Map {
	alone := &sync.Map{}
	for provider, group := range newEstate(t).groups() {
		t.Run(provider, func(t *testing.T) {
			t.Parallel()
			// Each request is spoiled for the subjects that ask it, read
			// together, where HQ holds what it can of the rest if it is still
			// asked then: what HQ holds is not read again beside each fault.
			type standing struct {
				*estate
				good   map[string]reading
				askers []subject
			}
			asked := map[string]standing{}
			estates := []*estate{newEstate(t)}
			if provider == "github" {
				estates = append(estates, settled(t)...)
			}
			for _, e := range estates {
				good := e.sweep(group, nil)
				for name, read := range good {
					if sent := string(read.sent); read.err != nil || sent == "null" || sent == "[]" {
						t.Fatalf("the estate reads nothing of %s: %v, refused %+v", name, read.err, read.refused)
					}
				}
				askers := map[string][]subject{}
				for _, s := range group {
					e.sweep([]subject{s}, nil)
					for _, request := range slices.Compact(slices.Sorted(slices.Values(e.requests()))) {
						askers[request] = append(askers[request], s)
					}
				}
				for request, group := range askers {
					asked[request] = standing{e, good, group}
				}
			}
			for request, at := range asked {
				t.Run(request, func(t *testing.T) {
					t.Parallel()
					own := newEstate(t)
					own.declared, own.plan = at.declared, at.plan
					for _, bad := range faults(request, at.given[request]) {
						bad.fault.request = request
						own.sweptBadly(at.askers, at.good, bad, alone)
					}
				})
			}
		})
	}
	return alone
}

// sweptBadly fails where a subject of the group reads bad as an answer.
func (e *estate) sweptBadly(group []subject, good map[string]reading, bad spoiled, alone *sync.Map) {
	e.t.Helper()
	got := e.sweep(group, &bad.fault)
	told := map[string][]runtime.FailureClass{}
	for name, read := range got {
		if classes := read.told(good[name]); len(classes) > 0 {
			told[name] = classes
		}
		if bytes.HasPrefix(read.sent, []byte("[{")) {
			for _, part := range read.refused {
				alone.Store(part.Part, true)
			}
		}
	}
	for _, s := range group {
		read := got[s.name]
		if classes := told[s.name]; classes != nil {
			if bad.classes != nil && !slices.ContainsFunc(classes, func(class runtime.FailureClass) bool { return slices.Contains(bad.classes, class) }) {
				e.t.Errorf("%s says %s as %q: %v %+v", s.name, bad.how, classes, read.err, read.refused)
			}
		} else if !s.tally && !bytes.Equal(read.sent, good[s.name].sent) {
			if at := unlike(s.name, good[s.name].said(), read.said(), len(told) > 0); at != "" {
				e.t.Errorf("%s reads %s as an answer: %s", s.name, bad.how, at)
			}
		}
	}
}

// told is the class of each failure the reading says that good did not.
func (r reading) told(good reading) []runtime.FailureClass {
	classes := []runtime.FailureClass{}
	if r.err != nil {
		class, _ := runtime.Classify(r.err)
		classes = append(classes, class)
	}
	for _, part := range r.refused {
		if !slices.Contains(good.refused, part) {
			classes = append(classes, part.Refusal)
		}
	}
	return classes
}

// unsaid is each member that says by itself what of it was not read, empty or
// short of an item, by its place in its record, and why nothing takes that for
// a reading.
var unsaid = map[string]string{
	"github.repository.fingerprint":              "HQ holds an empty one to be unknown, and has the repository read whole",
	"github.workflow_run.failures.test.job":      "0 has why the job failed asked again",
	"github.open_pull_request.failures.test.job": "0 has why the job failed asked again",
	"github.repository.pins.sha":                 "a ref nothing resolved stays as its workflow writes it",
	"tailscale.device.reach":                     "a port it does not name was not asked about",
}

// unlike is where got says something good does not, or "" where it says no
// more than that a member was not read: null with or without why, left out, or
// beside a read that is false. A member empty in place of a value passes only where another kind
// of the sweep tells why, or unsaid names it.
func unlike(at string, good, got any, toldBeside bool) string {
	if got == nil || reflect.DeepEqual(good, got) || got == 0.0 && unsaid[at] != "" {
		return ""
	}
	if empty := reflect.ValueOf(got); (empty.Kind() == reflect.String || empty.Kind() == reflect.Slice) && empty.Len() == 0 && (toldBeside || unsaid[at] != "") {
		return ""
	}
	switch good := good.(type) {
	case map[string]any:
		if got, ok := got.(map[string]any); ok {
			if got["read"] == false {
				return ""
			}
			for name, value := range got {
				if member, why := strings.CutSuffix(name, "_unread"); why && value != "" && got[member] == nil {
					continue
				}
				if found := unlike(at+"."+name, good[name], value, toldBeside); found != "" {
					return found
				}
			}
			return ""
		}
	case []any:
		got, ok := got.([]any)
		if ok && unsaid[at] != "" && !slices.ContainsFunc(got, func(item any) bool {
			return !slices.ContainsFunc(good, func(held any) bool { return reflect.DeepEqual(held, item) })
		}) {
			return ""
		}
		if ok && len(got) == len(good) {
			for i := range got {
				if found := unlike(at, good[i], got[i], toldBeside); found != "" {
					return found
				}
			}
			return ""
		}
	}
	return fmt.Sprintf("%s is %.160v, not %.160v", at, got, good)
}

// otherwiseRefused is each part of a reading no refused request costs, and
// what does.
var otherwiseRefused = map[string]string{
	"acl_management": "a setting Tailscale answers null",
	"clients":        "AdGuard's setting that leaves client addresses out",
	"https":          "a setting Tailscale answers null",
}

// refusalsOf is each way a request can be refused, and what each is.
func refusalsOf(request string) []spoiled {
	credential := []runtime.FailureClass{runtime.FailureClassCredential}
	permission := []runtime.FailureClass{runtime.FailureClassPermission, runtime.FailureClassUnoffered}
	network := []runtime.FailureClass{runtime.FailureClassNetwork}
	switch command, _, _ := strings.Cut(request, " "); {
	case command == "ssh" || command == "TLS" || command == "op" || command == "unit":
		// A command's exit does not say why.
		credential, permission, network = nil, nil, nil
	case strings.HasSuffix(request, "/token"):
		// What refuses to exchange a credential refuses the credential.
		permission = credential
	}
	found := []spoiled{
		{"the credential refused", fault{status: http.StatusUnauthorized}, credential},
		{"the permission refused", fault{status: http.StatusForbidden}, permission},
		{"no answer", fault{}, network},
	}
	if strings.Contains(request, "/graphql") || strings.Contains(request, "cloudflare.example.com") && !strings.HasSuffix(request, "/sql") {
		found = append(found, spoiled{how: "a refusal answered 200", fault: fault{body: []byte(`{"success":false,"data":null,"errors":[{"code":10000,"message":"Authentication error"}]}`)}})
	}
	return found
}

// A request a provider refuses, or never answers, is said for what it is:
// the credential, the permission or the network, of the whole reading or of
// the part it was for. What was read around it never stands in as the whole.
func TestARefusedRequestIsSaidAsItsClass(t *testing.T) {
	var alone *sync.Map
	t.Run("each", func(t *testing.T) {
		alone = answeredBadly(t, func(request string, _ []byte) []spoiled { return refusalsOf(request) })
	})

	// Every part the contract declares is one that a refusal costs alone.
	t.Run("parts", func(t *testing.T) {
		for _, part := range api.MustWords("ReadingPartName", "enum") {
			if _, seen := alone.Load(runtime.ReadingPartName(part)); seen == (otherwiseRefused[part] != "") {
				t.Errorf("a refusal costs %q alone: %v", part, seen)
			}
		}
	})
}

// verbatim is each member of an answer that HQ keeps as it is written, or that
// its provider sends in either of two shapes: another there is an answer.
var verbatim = regexp.MustCompile(`/tailnet/-/acl \$\.|\?n0=\S+&owner=\S+ \$\.data\.r0|\.payload(\.image)?$|^GET (avatars|logs)\.|\.resources\.com\.cloudflare\.api\.account\.acct$`)

// An answer of another shape is an error or a refused part, or the member it
// spoiled is left unread. It is never a reading that says something else.
func TestAMalformedAnswerIsNeverRead(t *testing.T) {
	answeredBadly(t, func(request string, answer []byte) []spoiled {
		return slices.DeleteFunc(malformed(answer), func(bad spoiled) bool { return verbatim.MatchString(request + " " + bad.how) })
	})
}

// malformed is an answer spoiled each way it can be: the whole of it, then
// each member, a list's by its first item.
func malformed(answer []byte) []spoiled {
	found := []spoiled{}
	var spoil func(at string, value any, put func(any) any)
	spoil = func(at string, value any, put func(any) any) {
		var wrong any = "unexpected"
		switch value := value.(type) {
		case nil:
			return
		case map[string]any:
			for _, name := range slices.Sorted(maps.Keys(value)) {
				spoil(at+"."+name, value[name], func(member any) any {
					changed := maps.Clone(value)
					changed[name] = member
					return put(changed)
				})
			}
		case []any:
			if len(value) > 0 {
				spoil(at+"[0]", value[0], func(item any) any {
					changed := slices.Clone(value)
					changed[0] = item
					return put(changed)
				})
			}
		default:
			wrong = map[string]any{"unexpected": true}
		}
		body, err := json.Marshal(put(wrong))
		if err != nil {
			panic(err)
		}
		found = append(found, spoiled{how: at, fault: fault{body: body}})
	}
	var document any
	if json.Unmarshal(answer, &document) != nil {
		return []spoiled{{how: "$", fault: fault{body: []byte("unexpected")}}}
	}
	spoil("$", document, func(whole any) any { return whole })
	return found
}
