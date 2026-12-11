package host

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// automationSource is the repository whose runner image the fixture pins.
const automationSource Source = "example/hq"

const automationImageRef = "ghcr.io/example/hq/runner@sha256:" + "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

const automationNetworkJSON = `{"Name":"severino-hq-automation","Id":"4567cdef","Scope":"local","Driver":"bridge","EnableIPv4":true,"EnableIPv6":false,` +
	`"IPAM":{"Driver":"default","Options":null,"Config":[{"Subnet":"10.231.1.0/24","Gateway":"10.231.1.1"}]},"Internal":false,"Attachable":false,` +
	`"Containers":{},"Options":{"com.docker.network.bridge.name":"hq-automation0"},"Labels":{}}`

// change is the privilege profile of the fixture's one login that escalates.
const change = "example.change"

// worker is one launch of the automation worker against a fake docker and
// nft: every call made, what nft was given, and what each container found
// lent to it while it ran, by the profile it was told.
type worker struct {
	a       *Automation
	root    string
	grant   Grant
	docker  string
	mu      sync.Mutex
	calls   [][]string
	lent    map[string]map[string][]byte
	owned   []string
	stderr  bytes.Buffer
	running func(args []string)
	// pulled is whether the host holds the pinned image, as a deploy leaves it.
	pulled bool
	// queued is what HQ answers the ask of which profiles have work, given
	// the profiles asked; every one of them unless a test says otherwise.
	queued func(asked []string) (string, int)
}

func newWorker(t *testing.T) *worker {
	t.Helper()
	root := t.TempDir()
	w := &worker{root: root, docker: "exit 0", lent: map[string]map[string][]byte{}, pulled: true}
	w.queued = func(asked []string) (string, int) { return waitingAnswer(asked), 0 }
	secrets := filepath.Join(root, "secrets")
	for _, dir := range []string{filepath.Join(secrets, "ssh"), filepath.Join(root, "journal"), filepath.Join(root, "lib", "deploy", "automation"), filepath.Join(root, "grant")} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	write := func(path, body string) {
		if err := os.WriteFile(path, []byte(body), 0o400); err != nil {
			t.Fatal(err)
		}
	}
	write(filepath.Join(root, "lib", AutomationImage), automationImageRef+"\n")
	store := connections.Store{Vault: "Example", Item: "example"}
	transport := func(host, port, role string) *connections.SSHTransport {
		found := &connections.SSHTransport{Host: host, Port: port, User: "example-read", HostKey: "ssh-ed25519 AAAA", Identity: "key", Role: role}
		if role == connections.RunnerRole {
			found.Machine, found.Profile = host, connections.ReadProfile
		}
		return found
	}
	changing := transport("192.0.2.10", "22", connections.RunnerRole)
	changing.User, changing.Profile = "example-change", change
	document, err := connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{
		{Ref: "example-server", Provider: "ssh", Store: store, SSHTransport: transport("192.0.2.10", "22", connections.RunnerRole)},
		{Ref: "example-server-change", Provider: "ssh", Store: store, SSHTransport: changing},
		{Ref: "example-edge", Provider: "ssh", Store: store, SSHTransport: transport("198.51.100.7", "7722", connections.RunnerRole)},
		{Ref: "example-named", Provider: "ssh", Store: store, SSHTransport: transport("named.example.com", "22", connections.RunnerRole)},
		{Ref: "example-controller", Provider: "ssh", Store: store, SSHTransport: transport("198.51.100.7", "7722", "")},
		{Ref: "example-cloudflare", Provider: "cloudflare_api", Store: store, APIToken: &connections.APIToken{URL: "https://api.example.com", APIToken: secret.New(sentinel)}},
	}}.Encode()
	if err != nil {
		t.Fatal(err)
	}
	write(filepath.Join(secrets, "controller-connections.json"), string(document))
	for _, name := range []string{"example-server", "example-server.pub", "example-server-change", "example-server-change.pub",
		"example-edge", "example-edge.pub", "example-named", "example-named.pub",
		"example-controller", "example-controller.pub", "example-cloudflare.key", "known_hosts"} {
		write(filepath.Join(secrets, "ssh", name), name+"\n")
	}
	w.grant = Grant{Name: "automation-projects", Repositories: []string{"example/playbooks"},
		Permissions: map[string]string{"contents": "read"}, Path: filepath.Join(root, "grant", "github_token")}
	write(w.grant.Path, "example-token-one")

	machine := &Machine{Lib: filepath.Join(root, "lib"), Runs: filepath.Join(root, "runs")}
	machine.Owner = func(_ *os.Root, name string) error {
		w.mu.Lock()
		defer w.mu.Unlock()
		w.owned = append(w.owned, name)
		return nil
	}
	machine.Command = w.command
	w.a = &Automation{
		Machine:   machine,
		Source:    automationSource,
		SecretDir: secrets,
		Journal:   filepath.Join(root, "journal"),
		Mounts: func() ([]byte, error) {
			return []byte("/dev/sda1 " + filepath.Join(root, "journal") + " ext4 rw,nosuid,nodev,noexec,relatime 0 0\n"), nil
		},
		Project:     &AutomationConfig{Repository: "example/playbooks", Grant: w.grant.Name},
		Grants:      []Grant{w.grant},
		ID:          "example-host",
		Bound:       time.Hour,
		TokenPoll:   time.Hour,
		Connections: func() error { return nil },
		Lock:        func(context.Context) (func(), error) { return func() {}, nil },
		Stdout:      &bytes.Buffer{}, Stderr: &w.stderr,
	}
	return w
}

func (w *worker) command(ctx context.Context, name string, args ...string) *exec.Cmd {
	w.mu.Lock()
	w.calls = append(w.calls, append([]string{name}, args...))
	w.mu.Unlock()
	answer := func(out string, code int) *exec.Cmd {
		return exec.CommandContext(ctx, "/bin/sh", "-c", `printf '%s' "$1"; exit "$2"`, "sh", out, strconv.Itoa(code))
	}
	switch {
	case name == "docker" && args[0] == "run":
		w.collect(args)
		if w.running != nil {
			w.running(args)
		}
		return exec.CommandContext(ctx, "/bin/sh", "-c", w.docker)
	case name == "docker" && slices.Equal(args[:2], []string{"image", "inspect"}):
		if !w.pulled {
			return answer("", 1)
		}
		return answer("sha256:4567cdef\n", 0)
	case name == "docker" && slices.Equal(args[:2], []string{"network", "inspect"}):
		return answer(automationNetworkJSON, 0)
	case name == "docker" && len(args) > 3 && slices.Equal(args[:4], []string{"exec", hostcore.Container, "hq-controller", "waiting"}):
		return answer(w.queued(args[4:]))
	case name == "nft":
		return exec.CommandContext(ctx, "/bin/sh", "-c", `cat > "$1"`, "sh", filepath.Join(w.root, "loaded.nft"))
	}
	return answer("", 0)
}

// collect keeps every lent file a container would find, by its path in
// the container, under the profile it is told: the run's staging is gone
// once the launch returns.
func (w *worker) collect(args []string) {
	lent := map[string][]byte{}
	w.lent[environment(args)["HQ_AUTOMATION_PROFILE"]] = lent
	for i, arg := range args {
		source, target, ok := bind(arg)
		if i == 0 || args[i-1] != "--mount" || !ok {
			continue
		}
		if data, err := os.ReadFile(source); err == nil {
			lent[target] = data
			continue
		}
		entries, _ := os.ReadDir(source)
		for _, entry := range entries {
			if data, err := os.ReadFile(filepath.Join(source, entry.Name())); err == nil {
				lent[target+"/"+entry.Name()] = data
			}
		}
	}
}

// environment is what a container is told, by each variable's name.
func environment(args []string) map[string]string {
	env := map[string]string{}
	for i, arg := range args {
		if arg == "--env" {
			name, value, _ := strings.Cut(args[i+1], "=")
			env[name] = value
		}
	}
	return env
}

// run launches the worker and answers each container it ran, in order.
func (w *worker) run(t *testing.T) [][]string {
	t.Helper()
	if err := w.a.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	var ran [][]string
	for _, call := range w.calls {
		if runsContainer(call) {
			ran = append(ran, call[1:])
		}
	}
	if len(ran) == 0 {
		t.Fatalf("no container ran: %q", w.calls)
	}
	return ran
}

// Each privilege profile's worker is a container of its own, holding the
// identities of that profile's runner-role connections alone: never another
// profile's, the controller's connection to the same machine, a credential
// of another kind or a signing key. Each reads every runner connection,
// which names no secret, so the read profile's scan reports every login.
func TestEachProfilesWorkerIsLentOnlyItsOwnKeys(t *testing.T) {
	w := newWorker(t)

	ran := w.run(t)

	journals := map[string]bool{}
	for _, args := range ran {
		journals[environment(args)["HQ_AUTOMATION_JOURNAL"]] = true
	}
	if len(journals) != len(ran) {
		t.Errorf("two profiles' workers share a journal: %v", journals)
	}

	holds := map[string][]string{
		connections.ReadProfile: {"example-edge", "example-edge.pub", "example-server", "example-server.pub", "known_hosts"},
		change:                  {"example-server-change", "example-server-change.pub", "known_hosts"},
	}
	if len(w.lent) != len(holds) {
		t.Fatalf("the workers ran as %v", slices.Sorted(maps.Keys(w.lent)))
	}
	for profile, want := range holds {
		lent := w.lent[profile]
		document, err := connections.Decode(lent[automationConnections])
		if err != nil {
			t.Fatal(err)
		}
		var refs []string
		for _, connection := range document.Connections {
			refs = append(refs, connection.Ref)
		}
		if !slices.Equal(refs, []string{"example-edge", "example-server", "example-server-change"}) {
			t.Errorf("the %s worker is lent %v", profile, refs)
		}
		var files []string
		for target := range lent {
			if name, ok := strings.CutPrefix(target, automationSSH+"/"); ok {
				files = append(files, name)
			}
		}
		slices.Sort(files)
		if !slices.Equal(files, want) {
			t.Errorf("the %s worker holds %v, want %v", profile, files, want)
		}
		if string(lent[automationToken+"/"+automationTokenName]) != "example-token-one" {
			t.Errorf("the %s worker is not lent its grant's token", profile)
		}
		for target, data := range lent {
			if strings.Contains(string(data), sentinel) {
				t.Errorf("%s holds a credential the worker does not use", target)
			}
		}
	}
	if !strings.Contains(w.stderr.String(), "example-named") {
		t.Errorf("a runner connection the table cannot name is left out without a word: %q", w.stderr.String())
	}
	if entries, _ := os.ReadDir(w.a.SecretDir); slices.ContainsFunc(entries, func(e os.DirEntry) bool { return strings.HasPrefix(e.Name(), "automation.") }) {
		t.Error("the run's directory outlives the worker")
	}
}

// waitingAnswer is `hq-controller waiting`'s answer naming profiles.
func waitingAnswer(profiles []string) string {
	answer, _ := json.Marshal(map[string]any{"ok": true, "profiles": profiles})
	return string(answer)
}

// A pass starts a worker only for a profile HQ holds a queued run or scan
// for, so an idle pass starts no container and confines nothing; one HQ
// cannot answer starts every profile's, so no queued work is stranded.
func TestAPassStartsOnlyTheWorkersHQHoldsWorkFor(t *testing.T) {
	cases := []struct {
		name   string
		answer string
		code   int
		ran    []string
	}{
		{"nothing is queued", waitingAnswer([]string{}), 0, nil},
		{"one profile's run is queued", waitingAnswer([]string{change}), 0, []string{change}},
		{"HQ does not answer", `{"ok":false,"message":"The bridge has no such action."}`, 1, []string{change, connections.ReadProfile}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w := newWorker(t)
			w.queued = func(asked []string) (string, int) {
				if !slices.Equal(asked, []string{change, connections.ReadProfile}) {
					t.Errorf("HQ was asked of %v", asked)
				}
				return c.answer, c.code
			}
			if err := w.a.Run(context.Background()); err != nil {
				t.Fatal(err)
			}
			var ran []string
			for _, call := range w.calls {
				if runsContainer(call) {
					ran = append(ran, environment(call)["HQ_AUTOMATION_PROFILE"])
				}
				if c.ran == nil && call[0] == "nft" {
					t.Error("an idle pass loaded the worker's table")
				}
			}
			if !slices.Equal(ran, c.ran) {
				t.Errorf("the workers of %v started, want %v", ran, c.ran)
			}
		})
	}
}

// The worker's network is made and its table loaded, naming exactly the
// lent connections' destinations, before the container starts on it.
func TestTheWorkerReachesOnlyItsConnectionsBeyondPublicAddresses(t *testing.T) {
	w := newWorker(t)

	ran := w.run(t)

	var order []string
	for _, call := range w.calls {
		order = append(order, call[0]+" "+call[1])
	}
	if !slices.Equal(order, []string{"docker image", "docker exec", "docker network", "nft -f", "docker run", "docker run"}) {
		t.Fatalf("ran %q", w.calls)
	}
	loaded, err := os.ReadFile(filepath.Join(w.root, "loaded.nft"))
	if err != nil {
		t.Fatal(err)
	}
	want := automationEgress
	want.reach = []netip.AddrPort{netip.MustParseAddrPort("192.0.2.10:22"), netip.MustParseAddrPort("198.51.100.7:7722")}
	if string(loaded) != want.load() {
		t.Errorf("nft was given\n%s", loaded)
	}
	for _, args := range ran {
		if network := args[slices.Index(args, "--network")+1]; network != AutomationNetwork {
			t.Errorf("the worker runs on %s", network)
		}
	}
}

// The table as nft is given it: a destination in reach is let through the
// forward hook and, being one of the host's own addresses, the input hook,
// where the connection takes the address it was sent to as its source, so a
// login to the host itself comes from the host.
func TestTheWorkersTableIsTheRenderedOne(t *testing.T) {
	confined := automationEgress
	confined.reach = []netip.AddrPort{netip.MustParseAddrPort("192.0.2.10:22"), netip.MustParseAddrPort("198.51.100.7:7722")}
	want := `table inet severino_hq_automation {
	chain forward {
		type filter hook forward priority filter - 10; policy accept;
		iifname "hq-automation0" meta nfproto ipv6 drop
		iifname "hq-automation0" ip saddr != 10.231.1.0/24 drop
		ip saddr 10.231.1.0/24 ip daddr . tcp dport { 192.0.2.10 . 22, 198.51.100.7 . 7722 } accept
		ip saddr 10.231.1.0/24 ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 } drop
	}

	chain input {
		type filter hook input priority filter - 10; policy accept;
		ip saddr 10.231.1.0/24 ip daddr . tcp dport { 192.0.2.10 . 22, 198.51.100.7 . 7722 } accept
		iifname "hq-automation0" drop
		ip saddr 10.231.1.0/24 drop
	}

	chain source {
		type nat hook input priority srcnat; policy accept;
		iifname "hq-automation0" ip saddr 10.231.1.0/24 snat ip to ip daddr . tcp dport map { 192.0.2.10 . 22 : 192.0.2.10, 198.51.100.7 . 7722 : 198.51.100.7 }
	}
}
`
	if got := confined.rules(); got != want {
		t.Errorf("rendered\n%s\nwant\n%s", got, want)
	}
	// No two networks share addresses, so no table names another's
	// containers.
	tables := confinements(t)
	for one, a := range tables {
		for other, b := range tables {
			if one < other && (netip.MustParsePrefix(a.subnet).Overlaps(netip.MustParsePrefix(b.subnet)) || a.bridge == b.bridge || a.table == b.table || a.network == b.network) {
				t.Errorf("%s and %s share a network", one, other)
			}
		}
	}
}

// The container: the web account the bridge admits, no capability, a
// read-only root, the lent files read-only, the journal the one host path
// it writes, and the worker's own program, as the image the deploy verified:
// never one a registry answers at launch.
func TestTheWorkersContainerIsConfined(t *testing.T) {
	w := newWorker(t)

	for _, args := range w.run(t) {
		confined(t, w, args)
	}
}

func confined(t *testing.T, w *worker, args []string) {
	t.Helper()
	for _, want := range [][]string{
		{"--user", fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID)},
		{"--cap-drop", "ALL"},
		{"--security-opt", "no-new-privileges:true"},
		{"--entrypoint", "python"},
		{"--pull", "never"},
	} {
		if i := slices.Index(args, want[0]); i < 0 || args[i+1] != want[1] {
			t.Errorf("the container is not run with %v: %v", want, args)
		}
	}
	if !slices.Contains(args, "--read-only") || !slices.Equal(args[len(args)-3:], []string{automationImageRef, "-m", "hq_runner"}) {
		t.Errorf("the container is not the worker's read-only program: %v", args)
	}
	for i, arg := range args {
		if i == 0 || args[i-1] != "--mount" {
			continue
		}
		if !strings.HasSuffix(arg, ",readonly") && arg != "type=bind,source="+w.a.Journal+",target="+automationJournal {
			t.Errorf("the container may write %s", arg)
		}
		if strings.Contains(arg, "source="+volumeAt(filepath.Dir(BridgeSocket)).Name+",") {
			t.Errorf("the container is lent the controller's bridge: %s", arg)
		}
	}
	env := environment(args)
	for name, value := range map[string]string{
		"HQ_AUTOMATION_REPOSITORY":    "example/playbooks",
		"HQ_AUTOMATION_BRIDGE_SOCKET": AutomationBridgeSocket, "HQ_AUTOMATION_ID": "example-host",
		"HQ_AUTOMATION_TOKEN_FILE": automationToken + "/" + automationTokenName,
	} {
		if env[name] != value {
			t.Errorf("%s=%q, want %q", name, env[name], value)
		}
	}
}

// The variables the worker is told are the ones hq_runner reads, each one.
func TestTheWorkerIsToldWhatHqRunnerReads(t *testing.T) {
	source, err := os.ReadFile(filepath.Join("..", "..", "hq_runner", "__main__.py"))
	if err != nil {
		t.Fatal(err)
	}
	var read []string
	for line := range strings.SplitSeq(string(source), "\n") {
		if _, value, ok := strings.Cut(line, ` = "HQ_AUTOMATION_`); ok {
			read = append(read, "HQ_AUTOMATION_"+strings.TrimSuffix(strings.Fields(value)[0], `"`))
		}
	}
	args := AutomationArgs("example", automationImageRef, "/run", "/journal", "example-host", connections.ReadProfile,
		AutomationConfig{Repository: "example/playbooks", Grant: "example"})
	var told []string
	for i, arg := range args {
		if arg == "--env" {
			name, _, _ := strings.Cut(args[i+1], "=")
			told = append(told, name)
		}
	}
	slices.Sort(read)
	slices.Sort(told)
	if len(read) == 0 || !slices.Equal(told, read) {
		t.Errorf("the worker is told %v, hq_runner reads %v", told, read)
	}
}

// A token root replaces while the worker runs reaches the worker, already
// its own when it takes the name.
func TestTheWorkersTokenIsKeptCurrent(t *testing.T) {
	w := newWorker(t)
	run := t.TempDir()
	if err := os.Mkdir(filepath.Join(run, "token"), 0o700); err != nil {
		t.Fatal(err)
	}
	lent, err := w.a.lendToken(run, w.grant.Path, nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(w.grant.Path); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(w.grant.Path, []byte("example-token-two"), 0o400); err != nil {
		t.Fatal(err)
	}
	w.owned = nil

	if _, err := w.a.lendToken(run, w.grant.Path, lent); err != nil {
		t.Fatal(err)
	}

	data, err := os.ReadFile(filepath.Join(run, "token", automationTokenName))
	if err != nil || string(data) != "example-token-two" {
		t.Fatalf("the worker reads %q: %v", data, err)
	}
	if len(w.owned) != 1 || w.owned[0] == automationTokenName {
		t.Errorf("the token is given to the worker as %v, not before it takes its name", w.owned)
	}
	if entries, _ := os.ReadDir(filepath.Join(run, "token")); len(entries) != 1 {
		t.Errorf("the token directory holds %d files", len(entries))
	}
}

// A worker that outlives its bound is stopped and its container removed.
func TestAWorkerPastItsBoundIsRemoved(t *testing.T) {
	w := newWorker(t)
	w.a.Bound = 50 * time.Millisecond
	w.docker = "exec sleep 60"

	err := w.a.Run(context.Background())

	if err == nil {
		t.Fatal("a worker past its bound ended well")
	}
	last := w.calls[len(w.calls)-1]
	if !slices.Equal(last[:4], []string{"docker", "rm", "--force", w.calls[len(w.calls)-2][slices.Index(w.calls[len(w.calls)-2], "--name")+1]}) {
		t.Errorf("the container was left: %q", w.calls)
	}
}

// Nothing runs where there is nothing to run, or nothing to run it safely
// with: no automation entry, a tree with no worker image, a grant whose
// token is not placed yet, a table that cannot be loaded.
func TestNoWorkerStartsWithoutWhatItNeeds(t *testing.T) {
	for name, change := range map[string]func(w *worker) (fails bool){
		"no automation entry": func(w *worker) bool { w.a.Project = nil; return false },
		"no image":            func(w *worker) bool { _ = os.Remove(filepath.Join(w.a.Lib, AutomationImage)); return true },
		"no token yet":        func(w *worker) bool { _ = os.Remove(w.grant.Path); return true },
		"no journal":          func(w *worker) bool { _ = os.Remove(w.a.Journal); return true },
		"a journal that runs programs": func(w *worker) bool {
			w.a.Mounts = func() ([]byte, error) {
				return []byte("/dev/sda1 " + w.a.Journal + " ext4 rw,noexec 0 0\n/dev/sda1 " + w.a.Journal + " ext4 rw,relatime 0 0\n"), nil
			}
			return true
		},
		"a journal on no mount of its own": func(w *worker) bool {
			w.a.Mounts = func() ([]byte, error) { return []byte("/dev/sda1 / ext4 rw,noexec 0 0\n"), nil }
			return true
		},
		"an unpinned image": func(w *worker) bool {
			_ = os.Remove(filepath.Join(w.a.Lib, AutomationImage))
			_ = os.WriteFile(filepath.Join(w.a.Lib, AutomationImage), []byte("ghcr.io/example/hq/runner:latest\n"), 0o400)
			return true
		},
		"another repository's image": func(w *worker) bool {
			_ = os.Remove(filepath.Join(w.a.Lib, AutomationImage))
			_ = os.WriteFile(filepath.Join(w.a.Lib, AutomationImage), []byte(strings.Replace(automationImageRef, "example/hq", "example/other", 1)+"\n"), 0o400)
			return true
		},
		"an image no deploy pulled": func(w *worker) bool { w.pulled = false; return true },
	} {
		t.Run(name, func(t *testing.T) {
			w := newWorker(t)
			fails := change(w)

			err := w.a.Run(context.Background())

			if fails != (err != nil) {
				t.Errorf("Run returned %v", err)
			}
			if slices.ContainsFunc(w.calls, runsContainer) {
				t.Errorf("a worker ran: %q", w.calls)
			}
		})
	}
}

// A host's automation entry is refused unless its repository is GitHub's to
// name and its grant reads it.
func TestAHostsAutomationEntryIsReadStrictly(t *testing.T) {
	grant := `{"name": "automation-projects", "repositories": ["example/playbooks"], "permissions": {"contents": "read"}, "path": "/run/example-automation/github_token"}`
	declared := func(automation string) string {
		return strings.Replace(hostJSON, `"vault"`, `"grants": [`+grant+`], "automation": `+automation+`, "vault"`, 1)
	}
	valid := `{"repository": "example/playbooks", "grant": "automation-projects"}`
	config, err := ReadConfig([]byte(declared(valid)))
	if err != nil || config.Automation == nil || config.Automation.Grant != "automation-projects" {
		t.Fatalf("a valid entry is refused: %v", err)
	}
	if _, err := ReadConfig([]byte(declared(`{"repository": "example/public"}`))); err != nil {
		t.Errorf("a public repository's entry is refused: %v", err)
	}
	for name, automation := range map[string]string{
		"no repository":            `{"grant": "automation-projects"}`,
		"a repository that is not": `{"repository": "example"}`,
		"a grant the host lacks":   `{"repository": "example/playbooks", "grant": "example-other"}`,
		"a grant of another repo":  `{"repository": "example/other", "grant": "automation-projects"}`,
		"a key it does not know":   `{"repository": "example/playbooks", "revision": "main"}`,
	} {
		if _, err := ReadConfig([]byte(declared(automation))); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	for _, permissions := range []string{`{"contents": "write"}`, `{"contents": "read", "pull_requests": "write"}`, `{"contents": "admin"}`} {
		writes := strings.Replace(grant, `{"contents": "read"}`, permissions, 1)
		config := strings.Replace(hostJSON, `"vault"`, `"grants": [`+writes+`], "automation": `+valid+`, "vault"`, 1)
		if _, err := ReadConfig([]byte(config)); err == nil {
			t.Errorf("a grant of %s is accepted", permissions)
		}
	}
}

func TestTheExampleHostRunsAWorker(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "..", "deploy", "host.example.json"))
	if err != nil {
		t.Fatal(err)
	}
	config, err := ReadConfig(data)
	if err != nil || config.Automation == nil || config.Automation.Grant == "" {
		t.Fatalf("the example declares no worker with a grant: %v", err)
	}
}

// The units start the worker the way the launcher and HQ expect: its path
// waits on the doorbell HQ rings, the service removes it before claiming,
// runs hq-host automation and outlasts the bound, and the tmpfiles rule
// makes its journal its own.
func TestTheAutomationUnitsAreWhereTheLayoutSays(t *testing.T) {
	systemd := filepath.Join("..", "..", "deploy", "systemd")
	path := filepath.Join(systemd, "severino-hq-ring@.path")
	if got := strings.ReplaceAll(unitValue(t, path, "PathExists"), "%i", "automation"); got != AutomationDoorbell {
		t.Errorf("the path waits on %q, not %s", got, AutomationDoorbell)
	}
	if got := strings.ReplaceAll(unitValue(t, path, "Unit"), "%i", "automation"); got != AutomationUnit {
		t.Errorf("the path starts %q", got)
	}
	if got := unitValue(t, filepath.Join(systemd, "severino-hq-automation.timer"), "Unit"); got != AutomationUnit {
		t.Errorf("the timer starts %q", got)
	}
	service := filepath.Join(systemd, AutomationUnit)
	if got := unitValue(t, service, "ExecStartPre"); got != "/bin/rm -f "+AutomationDoorbell {
		t.Errorf("the worker does not remove its doorbell before it claims: %q", got)
	}
	if got := unitValue(t, service, "ExecStart"); got != HostProgram+" automation" {
		t.Errorf("the unit runs %q", got)
	}
	if got, bound := unitSetting(t, AutomationUnit, "TimeoutStartSec"), AutomationBound+time.Minute; got <= bound {
		t.Errorf("the unit stops the worker at %s, before its removal at %s", got, bound)
	}
	writable := strings.Fields(unitValue(t, service, "ReadWritePaths"))
	for _, dir := range []string{hostcore.SecretDir, hostcore.RunDir} {
		if !slices.Contains(writable, dir) {
			t.Errorf("the worker's unit may not write %s", dir)
		}
	}
	rules, err := os.ReadFile(filepath.Join("..", "..", "deploy", "tmpfiles", "severino-hq.conf"))
	if err != nil {
		t.Fatal(err)
	}
	if want := fmt.Sprintf("d %s 0700 %d %d -", AutomationState, hostcore.WebUID, hostcore.WebGID); !slices.Contains(strings.Split(string(rules), "\n"), want) {
		t.Errorf("no tmpfiles rule %q makes the journal the worker's alone", want)
	}
}

// The dry launch: what root runs on a host for the example configuration,
// printed with -v.
func TestADryLaunchShowsTheWorkersContainer(t *testing.T) {
	w := newWorker(t)
	w.a.SecretDir = filepath.Join(w.root, "secrets")

	args := w.run(t)[0]

	run := ""
	for _, arg := range args {
		if source, target, ok := bind(arg); ok && target == automationConnections {
			run = filepath.Dir(source)
		}
	}
	var lines []string
	for i := 0; i < len(args); i++ {
		if strings.HasPrefix(args[i], "--") && !slices.Contains([]string{"--rm", "--read-only", "--no-healthcheck"}, args[i]) {
			lines = append(lines, args[i]+" "+args[i+1])
			i++
			continue
		}
		lines = append(lines, args[i])
	}
	shown := strings.NewReplacer(run, hostcore.SecretDir+"/automation.<run>", w.a.Journal, AutomationState).Replace("docker " + strings.Join(lines, " \\\n  "))
	t.Logf("\n%s", shown)
	loaded, _ := os.ReadFile(filepath.Join(w.root, "loaded.nft"))
	t.Logf("nft -f -\n%s", loaded)
}
