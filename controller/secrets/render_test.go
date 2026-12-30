package secrets

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/secrets/connect"
	"github.com/joeseverino/severino-hq/controller/secrets/connect/testclient"
	"github.com/joeseverino/severino-hq/controller/secrets/connecttest"
	"github.com/joeseverino/severino-hq/controller/secrets/install"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
	"github.com/joeseverino/severino-hq/controller/secretstatus"
)

type (
	item  = connecttest.Item
	field = connecttest.Field
)

var f, b, id = connecttest.F, connecttest.B, connecttest.ID

// Values that must never reach a log line, an error or the status document.
const (
	secretToken  = "sentinel-provider-token-value"
	secretEnv    = "sentinel-application-secret"
	secretWriter = "sentinel-writer-token-value"
)

// The host key connections pin: a fresh one each run, never a literal.
var hostKey = connecttest.HostKey()

// fakeWeb is the web container. It loads the environment installed when it is
// restarted, and never sees one that is not whole: loaded is that text.
type fakeWeb struct {
	installed   bool
	env, loaded string
	refuses     error
	// untried is what a trial of an environment answers, and trials how many ran.
	untried  error
	trials   int
	restarts int
	// relistens is how often the listener's restart was queued, and unheard why
	// none is.
	relistens int
	unheard   error
}

func (w *fakeWeb) Relisten(context.Context) error {
	if w.unheard == nil {
		w.relistens++
	}
	return w.unheard
}
func (w *fakeWeb) Try(_ context.Context, path string) error {
	w.trials++
	_, err := os.ReadFile(path)
	return errors.Join(w.untried, err)
}
func (w *fakeWeb) Installed(context.Context) bool { return w.installed }
func (w *fakeWeb) Restart(context.Context) error {
	w.restarts++
	data, err := os.ReadFile(w.env)
	w.loaded = string(data)
	return errors.Join(w.refuses, err)
}

// machine is a machine: a Connect, the directories, the unit's credentials.
type machine struct {
	t        *testing.T
	fake     *connecttest.Fake
	runner   *Runner
	web      *fakeWeb
	log      *bytes.Buffer
	now      time.Time
	mountErr error
	creds    string
}

// envItem is an application environment item: the variables the shipped
// registry requires, and two it does not.
func envItem() item {
	return item{ID: id(900), Title: "example env", Version: 1, Fields: []field{
		f("DJANGO_SECRET_KEY", secretEnv), f("EXAMPLE_A", "value"), f("EXAMPLE_B", "value"),
		f("DJANGO_ALLOWED_HOSTS", "hq.example.com"),
	}}
}

func apiToken(n int, ref, prefix string) item {
	return item{ID: id(n), Title: "Example " + ref, Version: 1, Fields: []field{
		f("connection_ref", ref), f("projection", "api_token"), f("env_prefix", prefix),
		b("credential", secretToken), f("website", "https://api.example.com"),
	}}
}

func sshConnection(n int) item {
	return item{ID: id(n), Version: 1, Fields: []field{
		f("connection_ref", "edge"), f("projection", "ssh_transport"), f("env_prefix", "EDGE"),
		f("host", "edge.example.com"), f("port", "2222"), f("user", "deploy"),
		f("host_key", hostKey), f("identity", "Edge deploy key"),
	}}
}

// unreached is the Connect deadline of a case not about that deadline: longer
// than any test binary runs, so a loaded machine never turns its outcome. A
// case about the deadline sets its own.
const unreached = 24 * time.Hour

func newHost(t *testing.T, items ...item) *machine {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	h := &machine{t: t, web: &fakeWeb{}, log: &bytes.Buffer{}, now: time.Date(2026, 10, 4, 12, 0, 0, 0, time.UTC),
		creds: filepath.Join(root, "credentials")}
	h.fake = connecttest.New(t, append(items, envItem())...)
	runtime := filepath.Join(root, "runtime")
	for _, dir := range []string{runtime, h.creds} {
		if err := os.Mkdir(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	h.credential(connecttest.Token + "\n")
	h.runner = &Runner{
		Config: Config{
			Vault: connecttest.VaultName, EnvItem: "example env", Endpoint: h.fake.Server.URL,
			CredentialsDir: h.creds, ConnectCredential: "op_connect_example",
			Layout: install.Layout{RuntimeDir: runtime, WebDir: filepath.Join(runtime, "web"),
				RootUID: os.Getuid(), RootGID: os.Getgid(), WebUID: os.Getuid(), WebGID: os.Getgid()},
			RegistryPath:   "../../hq/config/controller-connections.json",
			ConnectTimeout: unreached, FullEvery: 24 * time.Hour,
		},
		Mounts: func(string) error { return h.mountErr },
		open: func(endpoint string, token connect.Token) (*connect.Client, error) {
			return testclient.New(t, endpoint, token)
		},
		Web:   h.web,
		Log:   slog.New(slog.NewTextHandler(h.log, &slog.HandlerOptions{Level: slog.LevelDebug})),
		Now:   func() time.Time { return h.now },
		Sleep: func(context.Context, time.Duration) error { return nil },
	}
	h.web.env = h.appEnv()
	return h
}

// put writes a file whatever stood at the path.
func (h *machine) put(path, body string, mode os.FileMode) {
	h.t.Helper()
	if err := errors.Join(os.MkdirAll(filepath.Dir(path), 0o700), os.RemoveAll(path), os.WriteFile(path, []byte(body), mode), os.Chmod(path, mode)); err != nil {
		h.t.Fatal(err)
	}
}

// credential writes the Connect token the example project's credential names.
func (h *machine) credential(value string) {
	h.put(filepath.Join(h.creds, "op_connect_example"), value, 0o400)
}

func (h *machine) layout() install.Layout { return h.runner.Config.Layout }
func (h *machine) appEnv() string         { return filepath.Join(h.layout().WebDir, install.AppEnvName) }

// connection is the document's connection held under ref, or one that holds nothing.
func connection(document connections.Document, ref string) connections.Connection {
	for _, found := range document.Connections {
		if found.Ref == ref {
			return found
		}
	}
	return connections.Connection{}
}

func (h *machine) document() string {
	return filepath.Join(h.layout().RuntimeDir, install.ConnectionsName)
}
func (h *machine) ssh(name string) string {
	return filepath.Join(h.layout().RuntimeDir, install.SSHDirName, name)
}

func (h *machine) run() (Result, error) {
	h.t.Helper()
	result, err := h.runner.Run(context.Background())
	h.noLeak(err)
	return result, err
}

func (h *machine) ok() Result {
	h.t.Helper()
	result, err := h.run()
	if err != nil {
		h.t.Fatalf("render failed: %v\n%s", err, h.log)
	}
	return result
}

// noLeak asserts that no credential reached the log, the error, the status
// document, or a file the renderer leaves readable beyond its own.
func (h *machine) noLeak(err error) {
	h.t.Helper()
	surfaces := map[string]string{"log": h.log.String()}
	if err != nil {
		surfaces["error"] = err.Error()
	}
	if status, readErr := os.ReadFile(filepath.Join(h.layout().RuntimeDir, secretstatus.Name)); readErr == nil {
		surfaces["status document"] = string(status)
	}
	for where, text := range surfaces {
		for _, secret := range []string{connecttest.Token, secretToken, secretEnv, secretWriter, "PRIVATE KEY"} {
			if strings.Contains(text, secret) {
				h.t.Fatalf("the %s carries a credential (%s...)", where, secret[:12])
			}
		}
		if strings.Contains(text, connecttest.VaultName) || strings.Contains(text, "Example ") || strings.Contains(text, "example env") {
			h.t.Fatalf("the %s names the vault or an item: %s", where, text)
		}
	}
}

func (h *machine) status() secretstatus.Status {
	h.t.Helper()
	data, err := os.ReadFile(filepath.Join(h.layout().RuntimeDir, secretstatus.Name))
	if err != nil {
		h.t.Fatal(err)
	}
	status, err := secretstatus.Decode(data)
	if err != nil {
		h.t.Fatalf("the status document is not its declared shape: %v\n%s", err, data)
	}
	return status
}

func (h *machine) staging() []string {
	found, _ := filepath.Glob(filepath.Join(h.layout().RuntimeDir, ".refresh.*"))
	return found
}

// kept is one installed file as a reader has it: the inode and its content.
type kept struct {
	inode   uint64
	content string
}

// files is each file a consumer reads, by name.
func (h *machine) files() map[string]kept {
	h.t.Helper()
	paths := []string{h.appEnv(), h.document()}
	entries, _ := os.ReadDir(filepath.Dir(h.ssh("x")))
	for _, entry := range entries {
		paths = append(paths, h.ssh(entry.Name()))
	}
	found := map[string]kept{}
	for _, path := range paths {
		if info, err := os.Lstat(path); err == nil {
			content := "a directory"
			if !info.IsDir() {
				content = read(h.t, path)
			}
			found[filepath.Base(path)] = kept{uint64(info.Sys().(*syscall.Stat_t).Ino), content}
		}
	}
	return found
}

// differing names each file that is not the same in both.
func differing(before, after map[string]kept) []string {
	names := maps.Clone(before)
	maps.Copy(names, after)
	maps.DeleteFunc(names, func(name string, _ kept) bool { return before[name] == after[name] })
	return slices.Sorted(maps.Keys(names))
}

func read(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func mode(t *testing.T, path string) os.FileMode {
	t.Helper()
	info, err := os.Lstat(path)
	if err != nil {
		t.Fatal(err)
	}
	return info.Mode().Perm()
}

func TestAFirstRenderInstallsEveryConsumersFile(t *testing.T) {
	key := connecttest.Ed25519Key(t)
	signing, archived, deleted := connecttest.Ed25519Key(t), apiToken(6, "retired", "RETIRED"), apiToken(7, "deleted", "DELETED")
	archived.State, deleted.State = "ARCHIVED", "DELETED"
	h := newHost(t, apiToken(1, "example", "EXAMPLE"), sshConnection(2),
		connecttest.KeyItem(id(3), "Edge deploy key", key.PKCS8, key.Public),
		item{ID: id(4), Version: 1, Fields: []field{f("connection_ref", "github"), f("projection", "github_app"),
			f("env_prefix", "GITHUB"), f("app_id", "12345"), f("signing_key", "Example app key")}},
		connecttest.KeyItem(id(5), "Example app key", signing.PKCS8, signing.Public), archived, deleted)
	h.web.installed = true

	result := h.ok()
	if result.Outcome != "rendered" || !result.Changed || !result.WebChanged || !result.Restarted || h.web.restarts != 1 {
		t.Fatalf("result: %+v", result)
	}
	env := read(t, h.appEnv())
	if !strings.HasPrefix(env, "DJANGO_SECRET_KEY='"+secretEnv+"'\nEXAMPLE_A='value'\n") || strings.Count(env, "\n") != 4 || mode(t, h.appEnv()) != 0o400 {
		t.Fatalf("application environment (mode %o):\n%s", mode(t, h.appEnv()), env)
	}
	if mode(t, h.document()) != 0o400 {
		t.Fatalf("connections document mode %o", mode(t, h.document()))
	}
	document, err := connections.ReadFile(h.document(), os.Getuid())
	if err != nil {
		t.Fatalf("the controller would refuse the document: %v", err)
	}
	example, edge := connection(document, "example"), connection(document, "edge")
	if example.APIToken == nil || example.APIToken.APIToken != secret.New(secretToken) || edge.SSHTransport == nil || edge.SSHTransport.Host != "edge.example.com" ||
		example.Store.Vault != connecttest.VaultName || example.Store.Item != id(1) {
		t.Fatal("the document does not hold the connections")
	}
	if read(t, h.ssh("known_hosts")) != "[edge.example.com]:2222 "+hostKey+"\n" || mode(t, h.ssh("edge")) != 0o400 ||
		read(t, h.ssh("edge.pub")) != key.Public+"\n" || mode(t, h.ssh("edge.pub")) != 0o444 {
		t.Fatal("identities")
	}
	if read(t, h.ssh("github.key")) != signing.PKCS8 || mode(t, h.ssh("github.key")) != 0o400 || read(t, h.ssh("github.key.pub")) != signing.Public+"\n" {
		t.Fatal("the signing key was not rendered as the item's PKCS#8 key")
	}
	if len(document.Connections) != 3 || h.fake.Count("/v1/vaults/"+connecttest.VaultID+"/items/"+id(6)) != 0 {
		t.Fatalf("an archived or deleted item was read, or rendered among %d connections", len(document.Connections))
	}
	if len(h.staging()) != 0 {
		t.Fatalf("staging was left behind: %v", h.staging())
	}
	for _, dir := range []string{h.layout().RuntimeDir, h.layout().WebDir, filepath.Dir(h.ssh("x"))} {
		if mode(t, dir) != 0o700 {
			t.Fatalf("%s is mode %o", dir, mode(t, dir))
		}
	}
	status := h.status()
	if status.LastAttempt.Outcome != "rendered" || status.LastAttempt.Failure != "" || status.LastSuccess == nil ||
		!status.LastSuccess.At.Equal(h.now) || *status.LastSuccess.ContentVersion != 1 ||
		status.LastSuccess.Counts != (secretstatus.Counts{ItemsRead: 6, Connections: 3, AppVariables: 4, Identities: 1, SigningKeys: 1}) {
		t.Fatalf("status: %+v %+v", status.LastAttempt, status.LastSuccess)
	}
	if status.Connect == nil || status.Connect.Version != "1.8.1" || status.Connect.Dependencies[0] != (secretstatus.Dependency{Service: "sync", Status: "ACTIVE"}) {
		t.Fatalf("connect status: %+v", status.Connect)
	}
	// The token went to Connect and nowhere else: not to a file, not to the
	// unauthenticated health read.
	if err := filepath.WalkDir(filepath.Dir(h.layout().RuntimeDir), func(path string, entry os.DirEntry, _ error) error {
		if entry.Type().IsRegular() && !strings.HasPrefix(path, h.creds) && strings.Contains(read(t, path), connecttest.Token) {
			t.Fatalf("the reader token was written to %s", path)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

// hold changes the credential the vault's item with that identifier holds.
func (h *machine) hold(item, value string) {
	h.fake.Edit(func(vault *connecttest.State) {
		for _, each := range vault.Items {
			for index := range each.Fields {
				if each.ID == item && each.Fields[index].ID == "credential" {
					each.Fields[index].Value = &value
				}
			}
		}
	})
}

// A run reads the whole vault when anything it is rendered from changed, or an
// installed file is not as it was left, and replaces only the files that
// differ, each whole, so no reader sees half of one. The run after it costs two
// requests and touches nothing.
func TestARunRendersWhatChangedAndNothingElse(t *testing.T) {
	key, other := connecttest.Ed25519Key(t), connecttest.Ed25519Key(t)
	keyItem := func(key connecttest.Key) item {
		return connecttest.KeyItem(id(3), "Edge deploy key", key.PKCS8, key.Public)
	}
	h := newHost(t, apiToken(1, "example", "EXAMPLE"), sshConnection(2), keyItem(key),
		item{ID: id(4), Version: 1, Fields: []field{f("connection_ref", "publisher"), f("projection", "service_account"),
			f("env_prefix", "ONEPASSWORD"), f("provider", "onepassword"), b("credential", secretWriter)}})
	h.web.installed = true
	const env, document = install.AppEnvName, install.ConnectionsName
	statePath := filepath.Join(h.layout().RuntimeDir, stateName)
	moved := filepath.Join(filepath.Dir(h.creds), "moved")
	h.ok()
	for _, step := range []struct {
		why    string
		change func()
		files  []string
	}{
		{"a new content version of the same content", func() { h.fake.Edit(func(*connecttest.State) {}) }, nil},
		{"a new attribute version", func() { h.fake.Set(func(s *connecttest.State) { s.AttributeVersion++ }) }, nil},
		{"a day without a full read", func() { h.now = h.now.Add(25 * time.Hour) }, nil},
		{"a clock set back", func() { h.now = h.now.Add(-48 * time.Hour) }, nil},
		// The document installed is in a format this release's controller refuses.
		{"a render of another document version", func() {
			var left state
			if err := json.Unmarshal([]byte(read(t, statePath)), &left); err != nil {
				t.Fatal(err)
			}
			config := h.runner.Config
			left.Inputs = digest(left.Salt, []byte("hq-secrets/1"), []byte(read(t, config.RegistryPath)), []byte(config.Vault), []byte(config.EnvItem),
				[]byte(config.Layout.RuntimeDir), []byte(config.Layout.WebDir))
			data, err := json.Marshal(left)
			if err != nil {
				t.Fatal(err)
			}
			h.put(statePath, string(data), 0o600)
		}, nil},
		{"a removed state file", func() { os.Remove(statePath) }, nil},
		{"a rotated credential", func() { h.hold(id(1), secretToken+"-rotated") }, []string{document}},
		{"a rotated writer's token", func() { h.hold(id(4), secretWriter+"-rotated") }, []string{document}},
		{"a rotated application secret", h.rotate, []string{env}},
		{"a shorter application secret", func() {
			h.fake.Edit(func(vault *connecttest.State) { *vault.Items[len(vault.Items)-1].Fields[1].Value = "s" })
		}, []string{env}},
		{"a rotated identity", func() {
			h.fake.Edit(func(vault *connecttest.State) { vault.Items[2] = keyItem(other) })
		}, []string{"edge", "edge.pub"}},
		{"an edited document", func() { h.put(h.document(), "{}", 0o400) }, []string{document}},
		{"a loosened mode", func() { h.put(h.document(), read(t, h.document()), 0o444) }, []string{document}},
		{"a linked document", func() {
			if err := errors.Join(os.Rename(h.document(), moved), os.Symlink(moved, h.document())); err != nil {
				t.Fatal(err)
			}
		}, []string{document}},
		{"a directory at the document's name", func() {
			if err := errors.Join(os.Remove(h.document()), os.MkdirAll(filepath.Join(h.document(), "nested"), 0o700)); err != nil {
				t.Fatal(err)
			}
		}, []string{document}},
		{"a removed identity", func() { os.Remove(h.ssh("edge")) }, []string{"edge"}},
		{"a removed application environment", func() { os.Remove(h.appEnv()) }, []string{env}},
		{"an identity of no connection", func() { h.put(h.ssh("planted"), "x", 0o400) }, []string{"planted"}},
		{"a stray directory among the identities", func() {
			if err := os.MkdirAll(filepath.Join(h.ssh("stray"), "deep"), 0o700); err != nil {
				t.Fatal(err)
			}
		}, []string{"stray"}},
		{"a connection removed with its identity", func() {
			h.fake.Edit(func(vault *connecttest.State) { vault.Items = slices.Delete(slices.Clone(vault.Items), 1, 3) })
		}, []string{document, "edge", "edge.pub", "known_hosts"}},
	} {
		// A run with nothing to do, an hour after the last.
		before, requests, restarts, rendered := h.files(), len(h.fake.Requests()), h.web.restarts, h.status().LastSuccess
		h.now = h.now.Add(time.Hour)
		h.log.Reset()
		result, status := h.ok(), h.status()
		if result != (Result{Outcome: "current"}) || len(h.fake.Requests()) != requests+2 || h.web.restarts != restarts || !strings.Contains(h.log.String(), "secrets are current") {
			t.Fatalf("before %s, an unchanged hour cost %d requests: %+v", step.why, len(h.fake.Requests())-requests, result)
		}
		if changed := differing(before, h.files()); len(changed) != 0 {
			t.Fatalf("before %s, an unchanged run replaced %v", step.why, changed)
		}
		if status.LastAttempt.Outcome != "current" || !status.LastSuccess.At.Equal(h.now) || !status.LastSuccess.RenderedAt.Equal(rendered.RenderedAt) || status.LastSuccess.Counts != rendered.Counts {
			t.Fatalf("status after an unchanged run: %+v %+v", status.LastAttempt, status.LastSuccess)
		}

		step.change()
		before = h.files()
		result = h.ok()
		after := h.files()
		if changed := differing(before, after); result.Outcome != "rendered" || !slices.Equal(changed, step.files) || result.Changed != (len(changed) > 0) {
			t.Fatalf("%s replaced %v: %+v", step.why, changed, result)
		}
		ofTheWeb := slices.Contains(step.files, env)
		if result.WebChanged != ofTheWeb || result.Restarted != ofTheWeb || h.web.loaded != read(t, h.appEnv()) {
			t.Fatalf("%s: %+v, or the web container is on another environment", step.why, result)
		}
		for _, name := range step.files {
			if was, is := before[name], after[name]; was.inode != 0 && was.inode == is.inode {
				t.Fatalf("%s: %s was written over what its readers have open", step.why, name)
			}
		}
		if _, err := connections.ReadFile(h.document(), os.Getuid()); err != nil || strings.Contains(read(t, h.document()), connecttest.Token) {
			t.Fatalf("%s: the controller would refuse the document: %v", step.why, err)
		}
	}
	if read(t, h.ssh("known_hosts")) != "" {
		t.Fatal("a removed connection's host key is still pinned")
	}
}

// A refresh that fails changes nothing, says why and leaves the last success
// on record, and the next that can run does.
func TestAFailedRefreshPreservesEveryInstalledFile(t *testing.T) {
	key := connecttest.Ed25519Key(t)
	vault := func() []item {
		return []item{apiToken(1, "example", "EXAMPLE"), sshConnection(2),
			connecttest.KeyItem(id(3), "Edge deploy key", key.PKCS8, key.Public), envItem()}
	}
	items := "/v1/vaults/" + connecttest.VaultID + "/items"
	h := newHost(t, vault()[:3]...)
	h.web.installed = true
	h.ok()
	good, shipped := h.runner.Config, read(t, h.runner.Config.RegistryPath)
	answer := func(path string, status int, body string) func() {
		return func() {
			h.fake.Intercept(func(w http.ResponseWriter, r *http.Request) bool {
				if r.URL.Path != path {
					return false
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(status)
				_, _ = w.Write([]byte(body))
				return true
			})
		}
	}
	configured := func(change func(*Config)) func() { return func() { change(&h.runner.Config) } }
	registry := func(body string) func() {
		return func() {
			h.runner.Config.RegistryPath = filepath.Join(filepath.Dir(h.creds), "registry.json")
			h.put(h.runner.Config.RegistryPath, body, 0o600)
		}
	}
	for _, c := range []struct {
		name   string
		class  Failure
		change func()
	}{
		{"Connect unavailable", "connect_unavailable", func() {
			h.runner.Config.ConnectTimeout = 20 * time.Millisecond
			h.fake.Set(func(s *connecttest.State) { s.Unavailable = 1 << 30 })
		}},
		{"Connect not listening", "connect_unavailable", configured(func(c *Config) { c.ConnectTimeout, c.Endpoint = 20*time.Millisecond, "http://127.0.0.1:1" })},
		{"token refused", "connect_denied", func() { h.credential("another.token\n") }},
		{"empty token", "config", func() { h.credential("\n") }},
		{"malformed token", "config", func() { h.credential("two words\n") }},
		{"missing credential", "config", func() { os.Remove(filepath.Join(h.creds, "op_connect_example")) }},
		{"a credential past its bound", "config", func() { h.credential(strings.Repeat("a", 64<<10+1)) }},
		{"a credential others can write", "config", func() { h.put(filepath.Join(h.creds, "op_connect_example"), connecttest.Token, 0o420) }},
		{"a linked credential", "config", func() {
			path := filepath.Join(h.creds, "op_connect_example")
			if err := errors.Join(os.Rename(path, path+".linked"), os.Symlink(filepath.Base(path)+".linked", path)); err != nil {
				t.Fatal(err)
			}
		}},
		{"no credentials directory", "config", configured(func(c *Config) { c.CredentialsDir = "" })},
		{"credential name leaves the directory", "config", configured(func(c *Config) { c.ConnectCredential = "../op_connect_example" })},
		{"remote endpoint", "config", configured(func(c *Config) { c.Endpoint = "https://example.com" })},
		{"a registry of other labels", "content", registry(strings.ReplaceAll(shipped, `"label": "website"`, `"label": "address"`))},
		{"a registry naming connections", "config", registry(`{"schema_version":2,"projections":{},"connections":{}}`)},
		{"no registry", "config", configured(func(c *Config) { c.RegistryPath += ".missing" })},
		{"listing fails", "connect_unavailable", answer(items, 500, `{}`)},
		{"listing denied", "connect_denied", answer(items, 403, `{}`)},
		{"listing malformed", "connect_response", answer(items, 200, `{"not":"a list"}`)},
		{"listing empty", "content", answer(items, 200, `[]`)},
		{"an item fails", "connect_unavailable", answer(items+"/"+id(1), 502, `{}`)},
		{"an item is missing", "connect_response", answer(items+"/"+id(1), 404, `{}`)},
		{"an item is malformed", "connect_response", answer(items+"/"+id(1), 200, `{"id":7}`)},
		{"an item newer than its listing", "connect_unavailable", answer(items+"/"+id(1), 200,
			`{"id":"`+id(1)+`","version":99,"category":"LOGIN","vault":{"id":"`+connecttest.VaultID+`"}}`)},
		{"a vault that never holds still", "connect_unavailable", func() {
			h.fake.Intercept(func(_ http.ResponseWriter, r *http.Request) bool {
				if strings.HasPrefix(r.URL.Path, items+"/") {
					h.fake.Edit(func(*connecttest.State) {})
				}
				return false
			})
		}},
		{"the vault is not in scope", "connect_response", configured(func(c *Config) { c.Vault = "Another Vault" })},
		{"two vaults of the name", "connect_response", func() {
			h.fake.Set(func(s *connecttest.State) {
				s.ExtraVaults = []map[string]any{{"id": "wwwwwwwwwwwwwwwwwwwwwwwwww", "name": connecttest.VaultName}}
			})
		}},
		{"a vault with a malformed identifier", "connect_response", func() {
			h.runner.Config.Vault = "Another"
			h.fake.Set(func(s *connecttest.State) {
				s.ExtraVaults = []map[string]any{{"id": "not-an-identifier", "name": "Another"}}
			})
		}},
		{"a multi-line credential", "content", func() { h.hold(id(1), secretToken+"\nINJECTED=x") }},
	} {
		t.Run(c.name, func(t *testing.T) {
			h.t = t
			before, succeeded := h.files(), h.status().LastSuccess
			h.fake.Edit(func(*connecttest.State) {})
			c.change()
			h.now = h.now.Add(time.Hour)
			result, err := h.run()
			if err == nil || Class(err) != c.class {
				t.Fatalf("wanted a %s failure, got %q: %v", c.class, Class(err), err)
			}
			if changed := differing(before, h.files()); result.Changed || h.web.restarts != 1 || len(changed) != 0 || len(h.staging()) != 0 {
				t.Fatalf("a failed run replaced %v and left %v: %+v", changed, h.staging(), result)
			}
			status := h.status()
			if status.LastAttempt.Outcome != "failed" || status.LastAttempt.Failure != string(c.class) || !status.LastAttempt.At.Equal(h.now) {
				t.Fatalf("status attempt: %+v", status.LastAttempt)
			}
			if status.LastSuccess == nil || !status.LastSuccess.At.Equal(succeeded.At) || status.LastSuccess.Counts != succeeded.Counts {
				t.Fatalf("a failure rewrote the last success: %+v", status.LastSuccess)
			}

			h.runner.Config = good
			h.credential(connecttest.Token + "\n")
			h.fake.Intercept(nil)
			h.fake.Edit(func(s *connecttest.State) { s.Items, s.ExtraVaults, s.Unavailable = vault(), nil, 0 })
			if result := h.ok(); result.Outcome != "rendered" || len(differing(before, h.files())) != 0 {
				t.Fatalf("the run after the failure: %+v", result)
			}
		})
	}
}

// An environment HQ does not start on, or that cannot be tried, replaces
// nothing, and each run tries it again until one passes. A first environment
// and an unchanged one are not tried.
func TestAnEnvironmentHQDoesNotStartOnReplacesNothing(t *testing.T) {
	h := newHost(t)
	h.web.installed = true
	h.ok()
	h.now = h.now.Add(25 * time.Hour)
	h.ok()
	before := h.files()
	h.rotate()
	for class, untried := range map[Failure]error{RenderFailureContent: errWillNotStart, RenderFailureHost: install.Refuse("docker is away")} {
		h.web.untried = untried
		result, err := h.run()
		if Class(err) != class || result.Changed || h.web.restarts != 1 || h.owed() || len(differing(before, h.files())) != 0 || len(h.staging()) != 0 {
			t.Fatalf("%v: %+v after %d restarts: %v", untried, result, h.web.restarts, err)
		}
	}
	h.web.untried = nil
	h.ok()
	if h.web.trials != 3 || h.web.restarts != 2 || !strings.Contains(h.web.loaded, "rotated-") {
		t.Fatalf("%d trials, and an environment that passed was loaded after %d restarts", h.web.trials, h.web.restarts)
	}
}

// A host with nothing installed takes an empty inventory beside the
// application environment, so HQ starts before any provider is set up. Where
// connections are installed, a vault that resolves none is refused as content
// and they stay, while the environment it holds is still installed and loaded.
func TestAVaultWithNoConnectionsNeverReplacesInstalledOnes(t *testing.T) {
	h := newHost(t)
	h.web.installed = true
	holds := func(why string, want int) {
		t.Helper()
		document, err := connections.ReadFile(h.document(), os.Getuid())
		if err != nil || len(document.Connections) != want || mode(t, h.document()) != 0o400 || h.web.loaded != read(t, h.appEnv()) || len(h.staging()) != 0 {
			t.Fatalf("%s: %d connections installed: %v", why, len(document.Connections), err)
		}
	}
	h.ok()
	holds("a host with none", 0)
	if counts := h.status().LastSuccess.Counts; counts.Connections != 0 || counts.AppVariables != 4 {
		t.Fatalf("counts: %+v", counts)
	}
	h.fake.Edit(func(vault *connecttest.State) { vault.Items = []item{apiToken(1, "example", "EXAMPLE"), envItem()} })
	h.ok()
	holds("the first connection", 1)

	h.fake.Edit(func(vault *connecttest.State) { vault.Items = []item{envItem()} })
	h.rotate()
	installed := read(t, h.document())
	refused := func(why string) {
		t.Helper()
		if _, err := h.run(); Class(err) != "content" || !strings.Contains(err.Error(), "resolved none") || h.status().LastAttempt.Failure != "content" {
			t.Fatalf("%s: an empty vault replaced the installed connections: %v", why, err)
		}
		if read(t, h.document()) != installed || !strings.Contains(h.web.loaded, "rotated-") || h.web.restarts != 2 {
			t.Fatalf("%s: the connections were touched, or the environment not loaded after %d restarts", why, h.web.restarts)
		}
	}
	refused("the first run")
	refused("the next")
	holds("an emptied vault", 1)
	// An installed document that cannot be shown empty counts as holding some.
	h.put(h.document(), installed, 0o600)
	refused("a document that is not as it was installed")
	// Cleared by a reboot, the runtime directory holds nothing to keep.
	os.Remove(h.document())
	os.Remove(filepath.Join(h.layout().RuntimeDir, stateName))
	h.ok()
	holds("after a reboot", 0)
}

// A host that keeps its connections itself asks Connect nothing, and renders
// each one systemd decrypted for it: what a vault rendered before goes, one
// changed or removed is followed, and one that does not read leaves every
// installed file as it was.
func TestAHostThatKeepsItsConnectionsRendersThoseAlone(t *testing.T) {
	key := connecttest.Ed25519Key(t)
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	h.web.installed = true
	h.ok()
	asked := len(h.fake.Requests())
	h.runner.Config.Vault, h.runner.Config.EnvItem, h.runner.Config.Endpoint, h.runner.Config.ConnectCredential = "", "", "", ""
	hold := func(ref string, kept project.Kept) {
		data, err := json.Marshal(kept)
		if err != nil {
			t.Fatal(err)
		}
		h.put(filepath.Join(h.creds, project.KeptName(ref)), string(data), 0o400)
	}
	portainer := func(token string) project.Kept {
		return project.Kept{Provider: "portainer", Settings: map[string]string{"URL": "https://portainer.example.com", "API_TOKEN": token}}
	}
	holds := func(why string, refs ...string) {
		t.Helper()
		document, err := connections.ReadFile(h.document(), os.Getuid())
		found := []string{}
		for _, each := range document.Connections {
			found = append(found, each.Ref)
			if each.Store != (connections.Store{}) {
				t.Errorf("%s: %s says a vault holds it", why, each.Ref)
			}
		}
		if err != nil || !slices.Equal(found, refs) || read(t, h.appEnv()) != "" || h.web.loaded != "" {
			t.Fatalf("%s: %v installed: %v", why, found, err)
		}
		if status := h.status(); status.Connect != nil || status.LastSuccess.ContentVersion != nil || status.LastSuccess.Counts.Connections != len(refs) {
			t.Fatalf("%s: status %+v", why, status)
		}
	}
	h.ok()
	holds("a vault given up")

	hold("portainer", portainer(secretToken))
	hold("edge", project.Kept{Provider: "ssh", Settings: map[string]string{"HOST": "edge.example.com", "PORT": "22", "USER": "deploy", "HOST_KEY": hostKey, "IDENTITY": key.OpenSSH}})
	h.ok()
	holds("two kept", "edge", "portainer")
	if read(t, h.ssh("edge.pub")) != key.Public+"\n" || mode(t, h.ssh("edge")) != 0o400 {
		t.Fatal("the kept key is not the connection's identity")
	}
	before := h.files()
	if result := h.ok(); result.Changed || len(differing(before, h.files())) != 0 {
		t.Fatalf("a run on the same files replaced %v", differing(before, h.files()))
	}
	for why, body := range map[string]string{
		"no JSON": "{", "a field of no release": `{"provider":"portainer","settings":{},"token":"x"}`,
		"no such provider": `{"provider":"example","settings":{}}`, "no secret": `{"provider":"portainer","settings":{"URL":"https://portainer.example.com"}}`,
	} {
		h.put(filepath.Join(h.creds, project.KeptName("portainer")), body, 0o400)
		if _, err := h.run(); Class(err) != RenderFailureContent || !strings.Contains(err.Error(), "Connection portainer ") || len(differing(before, h.files())) != 0 {
			t.Errorf("%s: %v, having replaced %v", why, err, differing(before, h.files()))
		}
	}
	hold("portainer", portainer(secretWriter))
	os.Remove(filepath.Join(h.creds, project.KeptName("edge")))
	h.ok()
	holds("one changed and one removed", "portainer")
	if !strings.Contains(read(t, h.document()), secretWriter) {
		t.Error("the changed secret was not rendered")
	}
	if _, err := os.Lstat(h.ssh("edge")); err == nil {
		t.Error("the removed connection's identity stayed")
	}
	if now := len(h.fake.Requests()); now != asked {
		t.Errorf("Connect was asked %d times", now-asked)
	}
}

// A host that is not as the renderer needs it is refused before the
// credential is read or Connect asked. Each way a directory is unsafe is the
// install package's to refuse.
func TestAnUnsafeHostIsRefused(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	h.runner.Mounts = func(dir string) error {
		return install.CheckMountInfo([]byte("90 25 0:50 / "+dir+" rw - tmpfs tmpfs rw,nosuid,noswapfile\n"), dir)
	}
	// A run that reached for the credential fails as configuration instead.
	os.Remove(filepath.Join(h.creds, "op_connect_example"))
	if _, err := h.runner.Run(context.Background()); Class(err) != "host" {
		t.Fatalf("wanted a host refusal, got %q: %v", Class(err), err)
	}
	if asked := len(h.fake.Requests()); asked != 0 {
		t.Fatalf("Connect was asked %d times", asked)
	}
	if _, err := os.Lstat(h.appEnv()); err == nil {
		t.Fatal("a refused host was written to")
	}
}

// The container is restarted only for its own environment, the restart is owed
// until the container is healthy on it, and nothing else stands in its way.
func TestARestartIsOwedUntilTheContainerIsHealthy(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	h.ok()
	for _, step := range []struct {
		why      string
		change   func()
		class    Failure
		restarts int
		owed     bool
	}{
		{"no container to restart", h.rotate, "", 0, false},
		{"a container that comes back", func() { h.web.installed = true; h.rotate() }, "", 1, false},
		{"one that does not", func() { h.web.refuses = errors.New("the job failed"); h.rotate() }, "web_unhealthy", 1, true},
		{"still not healthy, with nothing changed", func() {}, "web_unhealthy", 1, true},
		{"healthy again while Connect is down", func() {
			h.web.refuses, h.runner.Config.ConnectTimeout = nil, 20*time.Millisecond
			h.fake.Set(func(s *connecttest.State) { s.Unavailable = 1 << 30 })
		}, "connect_unavailable", 1, false},
		{"Connect back", func() {
			h.runner.Config.ConnectTimeout = unreached
			h.fake.Set(func(s *connecttest.State) { s.Unavailable = 0 })
		}, "", 0, false},
		{"a mark that cannot be read", func() { h.put(filepath.Join(h.layout().RuntimeDir, pendingName), "not a mark", 0o600) }, "", 1, false},
		{"the container gone", func() { h.web.installed = false; h.rotate() }, "", 0, false},
	} {
		restarts := h.web.restarts
		step.change()
		result, err := h.run()
		if Class(err) != step.class || h.web.restarts != restarts+step.restarts || h.owed() != step.owed || result.Restarted != (step.restarts > 0) {
			t.Fatalf("%s: %q after %d restarts, owed=%t: %+v", step.why, Class(err), h.web.restarts-restarts, h.owed(), result)
		}
		if status := h.status(); status.LastAttempt.Failure != string(step.class) {
			t.Fatalf("%s: status %+v", step.why, status.LastAttempt)
		}
	}
}

// The listener is restarted for a changed connections document and nothing
// else. A run that ends as the document takes its place has queued the restart,
// and one that could not queue it leaves the document for the next.
func TestAChangedConnectionsDocumentRestartsTheListenerWhereverARunStops(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	h.ok()
	settled := func(why string, relistens int) {
		t.Helper()
		h.ok()
		if h.web.relistens != relistens || !strings.Contains(read(t, h.document()), "EXAMPLE-"+why) {
			t.Fatalf("%s: the listener was restarted %d times, not %d", why, h.web.relistens, relistens)
		}
	}
	change := func(why string) { h.hold(id(1), "EXAMPLE-"+why) }
	change("changed")
	settled("changed", 2)
	h.rotate()
	settled("changed", 2)

	change("ended")
	h.runner.fault = func(at string) error {
		if at == "controller" {
			return errors.New("injected failure")
		}
		return nil
	}
	if _, err := h.run(); err == nil || h.web.relistens != 3 {
		t.Fatalf("a run ended with the document in place and %d restarts queued: %v", h.web.relistens, err)
	}
	h.runner.fault = nil
	settled("ended", 3)

	change("refused")
	h.web.unheard = errors.New("no systemd")
	if _, err := h.run(); Class(err) != RenderFailureHost || strings.Contains(read(t, h.document()), "EXAMPLE-refused") {
		t.Fatalf("a document nothing was restarted for is in place: %v", err)
	}
	h.web.unheard = nil
	settled("refused", 4)
}

// rotate changes one application variable in the vault.
func (h *machine) rotate() {
	h.fake.Edit(func(vault *connecttest.State) {
		value := "rotated-" + strconv.Itoa(vault.ContentVersion)
		vault.Items[len(vault.Items)-1].Fields[1].Value = &value
	})
}

func (h *machine) owed() bool {
	_, err := os.Lstat(filepath.Join(h.layout().RuntimeDir, pendingName))
	return err == nil
}

// A rotated application secret reaches the running container. Whatever step
// stops a run, failed or killed, the restart is made once: in that run if the
// new environment was written and it can be, otherwise by the next.
func TestARotatedSecretReachesTheContainerWhereverARunStops(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	h.web.installed = true
	h.ok()
	for _, step := range []string{"marked", "web-env", "controller", "state"} {
		for _, how := range []string{"failed", "killed"} {
			before, restarts := h.web.loaded, h.web.restarts
			h.rotate()
			ctx, cancel := context.WithCancel(context.Background())
			stop := func(at string) error {
				if at != step {
					return nil
				}
				if how == "killed" {
					cancel()
				}
				return errors.New("injected failure")
			}
			h.runner.fault = stop
			result, err := h.runner.Run(ctx)
			h.noLeak(err)
			cancel()
			made := how != "killed" && step != "marked"
			if err == nil || result.Restarted != made || h.owed() == made || (h.web.loaded != before) != made || (read(t, h.appEnv()) == before) != (step == "marked") {
				t.Fatalf("%s at %s: %v %+v owed=%t", how, step, err, result, h.owed())
			}
			h.runner.fault = nil
			next := h.ok()
			if next.Restarted == made || h.web.restarts != restarts+1 || h.owed() || h.web.loaded != read(t, h.appEnv()) || h.web.loaded == before {
				t.Fatalf("after a run %s at %s: %+v, %d restarts, owed=%t", how, step, next, h.web.restarts-restarts, h.owed())
			}
			if _, err := connections.ReadFile(h.document(), os.Getuid()); err != nil || h.ok() != (Result{Outcome: "current"}) || h.web.restarts != restarts+1 {
				t.Fatalf("after a run %s at %s the host did not settle: %v", how, step, err)
			}
		}
	}
}

// The launcher copies the environment under the shared lock; the renderer
// must not rewrite it, or anything else, while a launcher holds that lock.
func TestNothingInstalledIsTouchedWhileALauncherHoldsTheLock(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	h.web.installed = true
	h.ok()
	before := h.files()
	launcher, err := os.OpenFile(filepath.Join(h.layout().RuntimeDir, "ssh.lock"), os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer launcher.Close()
	if err := syscall.Flock(int(launcher.Fd()), syscall.LOCK_SH); err != nil {
		t.Fatal(err)
	}
	h.rotate()
	h.hold(id(1), secretToken+"-rotated")
	// The run is stopped once the vault is read, so its wait for the launcher's lock ends it.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	h.runner.fault = func(string) error { cancel(); return nil }
	if _, err := h.runner.Run(ctx); Class(err) != "host" {
		t.Fatalf("the renderer went ahead under a launcher's lock: %v", err)
	}
	if changed := differing(before, h.files()); len(changed) != 0 || h.owed() || h.web.restarts != 1 {
		t.Fatalf("%v rewritten while a launcher could be copying them, owed=%t", changed, h.owed())
	}
	if err := syscall.Flock(int(launcher.Fd()), syscall.LOCK_UN); err != nil {
		t.Fatal(err)
	}
	h.runner.fault = nil
	if result := h.ok(); !result.WebChanged || !result.Restarted {
		t.Fatalf("after the launcher let go: %+v", result)
	}
}

func TestConcurrentRunsDoNotInterleave(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	entered, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	h.fake.Intercept(func(_ http.ResponseWriter, r *http.Request) bool {
		if strings.HasSuffix(r.URL.Path, "/items") {
			once.Do(func() {
				close(entered)
				<-release
			})
		}
		return false
	})
	first := make(chan error, 1)
	go func() {
		_, err := h.runner.Run(context.Background())
		first <- err
	}()
	<-entered
	// A second renderer, as a second process would be: its own runner.
	second := *h.runner
	var log bytes.Buffer
	second.Log = slog.New(slog.NewTextHandler(&log, nil))
	if _, err := second.Run(context.Background()); !errors.Is(err, install.ErrBusy) || Class(err) != "busy" {
		t.Errorf("a second renderer ran beside the first: %v", err)
	}
	if _, err := os.Lstat(filepath.Join(h.layout().RuntimeDir, secretstatus.Name)); err == nil {
		t.Error("the refused renderer wrote the status document under the running one")
	}
	if len(h.staging()) != 0 {
		t.Error("the refused renderer touched staging")
	}
	close(release)
	if err := <-first; err != nil {
		t.Fatalf("the first renderer failed: %v", err)
	}
	if h.ok().Outcome != "current" {
		t.Fatal("the lock outlived its run")
	}
}

func TestAVaultEditedMidReadIsReadAgain(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	edits := 1
	h.fake.Intercept(func(_ http.ResponseWriter, r *http.Request) bool {
		if strings.HasPrefix(r.URL.Path, "/v1/vaults/"+connecttest.VaultID+"/items/") && edits > 0 {
			edits--
			h.fake.Edit(func(*connecttest.State) {})
		}
		return false
	})
	h.ok()
	if listings := h.fake.Count("/v1/vaults/" + connecttest.VaultID + "/items"); listings < 4 {
		t.Fatalf("the vault was not read a second time: %d item requests", listings)
	}
	if status := h.status(); *status.LastSuccess.ContentVersion != 2 {
		t.Fatalf("the recorded version is not the one read: %d", *status.LastSuccess.ContentVersion)
	}
	// A host may name its vault by identifier, which is then where its
	// connections say they are kept.
	h.runner.Config.Vault = connecttest.VaultID
	h.ok()
	if document, _ := connections.ReadFile(h.document(), os.Getuid()); connection(document, "example").Store.Vault != connecttest.VaultID {
		t.Fatal("the store vault is not the vault as the host names it")
	}
}

func TestConnectIsUnlockedByTheAuthenticatedRequestAndWaitedFor(t *testing.T) {
	h := newHost(t, apiToken(1, "example", "EXAMPLE"))
	h.fake.Set(func(s *connecttest.State) {
		s.Unavailable = 4
		s.SyncStatus = "TOKEN_NEEDED"
	})
	h.ok()
	if !strings.Contains(h.log.String(), "attempts=5") {
		t.Fatalf("the retries were not reported: %s", h.log)
	}
	if first := h.fake.Requests()[0]; first != "/v1/vaults" || h.fake.Authorizations()[0] != "Bearer "+connecttest.Token {
		t.Fatalf("the first request was not the authenticated listing: %s", first)
	}
	if status := h.status(); status.Connect.Dependencies[0] != (secretstatus.Dependency{Service: "sync", Status: "TOKEN_NEEDED"}) {
		t.Fatalf("sync state was not recorded: %+v", status.Connect)
	}
	// After a start of its own it knows nothing of its sync, then says that, until its sync has started.
	says := []string{"TOKEN_NEEDED", "ACTIVE"}
	h.fake.Set(func(s *connecttest.State) { s.SyncStatus = "UNKNOWN" })
	h.runner.Sleep = func(context.Context, time.Duration) error {
		h.fake.Set(func(s *connecttest.State) { s.SyncStatus, says = says[0], says[1:] })
		return nil
	}
	h.ok()
	if status := h.status(); status.Connect.Dependencies[0].Status != "ACTIVE" {
		t.Fatalf("a sync that was starting was recorded as one that waits: %+v", status.Connect)
	}
	h.runner.Sleep = func(context.Context, time.Duration) error { return nil }
	// What an unauthenticated endpoint says is not copied into the document.
	h.fake.Edit(func(*connecttest.State) {})
	h.fake.Set(func(s *connecttest.State) { s.SyncStatus = "<script>" + secretToken + "</script>" })
	h.ok()
	if status := h.status(); status.Connect.Dependencies[0].Status != "unreadable" {
		t.Fatalf("free text from /health reached the status document: %+v", status.Connect)
	}
}

// Outside a test the client is connect.New: a port below 1024, on a host that
// reserves those ports for root.
func TestTheConnectPortMustBeOneOnlyRootCanListenOn(t *testing.T) {
	production := func(endpoint string, floor func() (int, error)) (*machine, error) {
		h := newHost(t, apiToken(1, "example", "EXAMPLE"))
		h.runner.open = nil
		h.runner.Config.Endpoint = endpoint
		h.runner.Config.ConnectTimeout = 20 * time.Millisecond
		h.runner.PortFloor = floor
		// A run that reached for the token fails as configuration instead.
		os.Remove(filepath.Join(h.creds, "op_connect_example"))
		_, err := h.run()
		return h, err
	}
	kernel := func(floor int) func() (int, error) { return func() (int, error) { return floor, nil } }
	// The test's own Connect is on a high port, as an impostor's would be.
	fake := newHost(t)
	for name, endpoint := range map[string]string{"an impostor's port": fake.fake.Server.URL, "8080": "http://127.0.0.1:8080", "1024": "http://127.0.0.1:1024"} {
		h, err := production(endpoint, kernel(1024))
		if !errors.Is(err, connect.ErrPort) || Class(err) != "config" || !strings.Contains(err.Error(), "below 1024") {
			t.Fatalf("%s was accepted: %v", name, err)
		}
		if len(fake.fake.Requests()) != 0 || len(h.fake.Requests()) != 0 {
			t.Fatalf("%s was dialed", name)
		}
	}
	// A host that lets any account bind low ports makes the rule mean nothing.
	for name, floor := range map[string]func() (int, error){
		"a floor of zero":        kernel(0),
		"a floor at the port":    kernel(1),
		"an unreadable floor":    func() (int, error) { return 0, errors.New("unreadable") },
		"no way to read a floor": nil,
	} {
		_, err := production("http://127.0.0.1:1", floor)
		if Class(err) != "host" {
			t.Fatalf("%s: wanted a host refusal, got %q: %v", name, Class(err), err)
		}
	}
	// A privileged port on a host that reserves it: the run goes on, to the
	// credential it was not given.
	for _, endpoint := range []string{"http://127.0.0.1:1", "http://127.0.0.1:1023"} {
		if _, err := production(endpoint, kernel(1024)); Class(err) != "config" || errors.Is(err, connect.ErrPort) {
			t.Fatalf("%s on a default host: %q %v", endpoint, Class(err), err)
		}
	}
}

func TestUnitWebDrivesHQThroughItsUnit(t *testing.T) {
	dir := t.TempDir()
	script := `#!/bin/sh
echo "$*" >> "` + dir + `/calls"
env > "` + dir + `/env"
case "$1" in show) cat "` + dir + `/state" ;; restart) exit "$(cat "` + dir + `/exit")" ;; *) exit 1 ;; esac
`
	exits := func(code string) error { return os.WriteFile(filepath.Join(dir, "exit"), []byte(code), 0o600) }
	if err := errors.Join(os.WriteFile(filepath.Join(dir, "systemctl"), []byte(script), 0o700), exits("0")); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+":"+os.Getenv("PATH"))
	t.Setenv("CREDENTIALS_DIRECTORY", "/run/credentials/example")
	t.Setenv("SEVERINO_SECRETS_VAULT", connecttest.VaultName)
	web := UnitWeb{Unit: "severino-hq-web.service", Listener: ListenerUnit}
	// One still starting may have read the environment before this one.
	for _, state := range []string{"activating", "active"} {
		if err := errors.Join(os.WriteFile(filepath.Join(dir, "state"), []byte(state+"\n"), 0o600), os.RemoveAll(filepath.Join(dir, "calls"))); err != nil {
			t.Fatal(err)
		}
		if !web.Installed(context.Background()) || web.Restart(context.Background()) != nil {
			t.Fatalf("%s: HQ was not driven", state)
		}
		if calls := read(t, filepath.Join(dir, "calls")); !strings.HasSuffix(calls, "\nrestart severino-hq-web.service\n") {
			t.Fatalf("%s: called %s", state, calls)
		}
		if err := web.Relisten(context.Background()); err != nil || !strings.HasSuffix(read(t, filepath.Join(dir, "calls")), "\nrestart --no-block severino-hq-listener.service\n") {
			t.Fatalf("%s: the listener's restart was not queued: %v", state, err)
		}
	}
	if env := read(t, filepath.Join(dir, "env")); strings.Contains(env, "CREDENTIALS_DIRECTORY") || strings.Contains(env, "SEVERINO_") {
		t.Fatalf("the child inherited the renderer's environment: %s", env)
	}
	// systemctl exits non-zero when the start it waited for failed.
	if err := exits("1"); err != nil {
		t.Fatal(err)
	}
	if web.Restart(context.Background()) == nil {
		t.Fatal("a unit that did not come back was taken for a healthy HQ")
	}
	t.Setenv("PATH", t.TempDir())
	if web.Installed(context.Background()) {
		t.Fatal("a host without systemd reported HQ up")
	}
}
