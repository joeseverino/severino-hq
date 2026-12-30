package host

import (
	"bytes"
	"context"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// change is the privilege profile of the fixture's one login that escalates.
const change = "example.change"

// rendered is the renderer's tmpfs under root, as it leaves it: a document of
// each kind of connection, each credential the word sentinel and its ref, and
// the identity files of each.
func rendered(t *testing.T, root string) string {
	t.Helper()
	secrets := filepath.Join(root, "secrets")
	token := func(ref, provider string) connections.Connection {
		return connections.Connection{Ref: ref, Provider: provider, Store: connections.Store{Vault: "Example", Item: ref},
			APIToken: &connections.APIToken{URL: "https://api.example.com", APIToken: secret.New("sentinel-" + ref)}}
	}
	login := func(ref, host, port, role, profile string) connections.Connection {
		machine := ""
		if role != "" {
			machine = host
		}
		return connections.Connection{Ref: ref, Provider: "ssh", Store: connections.Store{Vault: "Example", Item: ref},
			SSHTransport: &connections.SSHTransport{Host: host, Port: port, User: "example", HostKey: "ssh-ed25519 AAAA", Identity: ref, Role: role, Machine: machine, Profile: profile}}
	}
	events := token("example-events", string(runtime.ConnectionProviderCloudflareEvents))
	events.APIToken.URL = "wss://events.example.com/socket"
	write(t, secrets, connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{
		token("example-portainer", "portainer"), login("example-ssh", "198.51.100.7", "7722", "", ""), token("example-dns", "cloudflare_api"), events,
		login("example-edge", "198.51.100.7", "7722", connections.RunnerRole, connections.ReadProfile),
		login("example-named", "named.example.com", "22", connections.RunnerRole, connections.ReadProfile),
		login("example-server", "192.0.2.10", "22", connections.RunnerRole, connections.ReadProfile),
		login("example-server-change", "192.0.2.10", "22", connections.RunnerRole, change),
	}})
	for _, name := range []string{"example-ssh", "example-edge", "example-named", "example-server", "example-server-change", "example-dns.key"} {
		put(t, filepath.Join(secrets, "ssh", name), name+"\n")
		if !strings.HasSuffix(name, ".key") {
			put(t, filepath.Join(secrets, "ssh", name+".pub"), name+"\n")
		}
	}
	put(t, filepath.Join(secrets, "ssh", "known_hosts"), "known_hosts\n")
	put(t, filepath.Join(secrets, "web", hostcore.AppEnvName), "DJANGO_SECRET_KEY=sentinel-application\n")
	t.Cleanup(func() {
		if left, _ := filepath.Glob(filepath.Join(secrets, "*.*[0-9]*")); len(left) != 0 {
			t.Errorf("a run left the secrets it copied: %v", left)
		}
	})
	return secrets
}

// write is the connections document of the renderer's directory.
func write(t *testing.T, secrets string, document connections.Document) {
	t.Helper()
	data, err := document.Encode()
	if err != nil {
		t.Fatal(err)
	}
	put(t, filepath.Join(secrets, "controller-connections.json"), string(data))
}

// launch is a host that has everything a pass may be lent, but for a daemon
// that answers.
type launch struct {
	f          *fakeHost
	controller *Controller
	// container is what the pass does, given its out directory on the host.
	container func(out string)
	// passDue is what HQ answers the ask of whether a pass is due.
	passDue string
}

func newLaunch(t *testing.T) *launch {
	t.Helper()
	f := newFakeHost(t)
	f.running = running
	at := func(names ...string) string { return filepath.Join(append([]string{f.root}, names...)...) }
	for path, body := range map[string]string{
		at("unit", "unit.sock"): "", at("local", "listener.sock"): "",
		at("keys", LocalEventsTokenName): "example-token-local", at("keys", "EXAMPLE_WEBHOOK_SECRET"): "sentinel-sender",
		// The newest archive is the greatest name that is a file's.
		at("backups", "severino-hq-20291230T031500Z.tar.gz.age"): "", at("backups", "severino-hq-20291231T031500Z.tar.gz.age"): "", at("backups", "severino-hq-notes.txt"): "",
		at("op"): "",
	} {
		put(t, path, body)
	}
	if err := errors.Join(os.Symlink(at("elsewhere"), at("backups", "severino-hq-20991231T031500Z.tar.gz.age")), os.MkdirAll(at(RenovateSpool), 0o700)); err != nil {
		t.Fatal(err)
	}
	l := &launch{f: f, passDue: `{"ok":true,"due":true,"reason":"Work is queued."}`}
	f.Over(func(c hosttest.Call) (bool, error) {
		switch {
		case c.Is("docker run ") && l.container != nil:
			for _, arg := range c.Args {
				if out, target, ok := bind(arg); ok && target == controllerOut {
					l.container(out)
				}
			}
		case c.Line == "docker exec "+hostcore.Container+" hq-controller pass-due":
			return true, c.Says(l.passDue)
		case c.Is("nft list ", "systemctl ", "busctl "):
			return true, c.Fails("")
		}
		return false, nil
	})
	l.controller = &Controller{
		Machine:        f.machine,
		SecretDir:      rendered(t, f.root),
		Tailscaled:     at("absent.sock"),
		UnitSocket:     at("unit", "unit.sock"),
		LocalEvents:    at("local", "listener.sock"),
		LocalKeys:      at("keys"),
		Grants:         []Grant{relocated(DependencyUpdates, f.root)},
		WorkerBell:     at("automation-doorbell"),
		DependencyRun:  at("state", "renovate", "dependency-run.json"),
		MountTable:     at("absent-mounts"),
		Statfs:         func(string) (free, total uint64, err error) { return 59 << 20, 29 << 30, nil },
		OwnAddress:     func(context.Context, string) (string, error) { return "192.0.2.10", nil },
		RebootRequired: at("reboot-required"),
		Born:           func(string) (time.Time, error) { return time.Date(2029, 12, 31, 18, 0, 0, 0, time.UTC), nil },
		Mounted:        func(string) error { return nil },
		Connections:    func() error { return nil },
		Lock:           func(context.Context) (func(), error) { return func() {}, nil },
		LookPath:       func(name string) (string, error) { return at(name), nil },
		Now:            time.Now,
		Stdout:         io.Discard, Stderr: io.Discard,
		Log: slog.New(slog.DiscardHandler),
	}
	return l
}

// box is the container the last pass ran, a zero one where none did.
func (l *launch) box() ran {
	if len(l.f.ran) == 0 {
		return ran{}
	}
	return l.f.ran[len(l.f.ran)-1]
}

func bind(mount string) (source, target string, ok bool) {
	found := regexp.MustCompile(`^type=bind,source=([^,]+),target=([^,]+)`).FindStringSubmatch(mount)
	if found == nil {
		return "", "", false
	}
	return found[1], found[2], true
}

func (l *launch) run(t *testing.T, pass Pass) {
	t.Helper()
	if err := l.controller.Run(context.Background(), pass); err != nil {
		t.Fatal(err)
	}
}

// An applying pass starts its container only when it has something to do, a
// grant's token to mint or what HQ says is due, and one HQ cannot answer
// runs, so a missed answer never strands work. Each ends with one line saying
// why it ran and what each phase took, so its cost and cause are read from the
// journal.
func TestAPassRunsForWhatIsDueAndSaysWhy(t *testing.T) {
	const idle = `{"ok":true,"due":false,"reason":""}`
	for name, c := range map[string]struct {
		answer, reason string
		granted, runs  bool
	}{
		"HQ holds work":           {`{"ok":true,"due":true,"reason":"Work is queued."}`, `reason="Work is queued."`, false, true},
		"nothing is due":          {idle, "", false, false},
		"a grant's token is":      {idle, `reason="The example grant's token is due."`, true, true},
		"HQ does not answer":      {"", `reason="Couldn't ask HQ whether anything is due: `, false, true},
		"HQ answers it is not ok": {`{"ok":false}`, `reason="Couldn't ask HQ whether anything is due: `, false, true},
	} {
		t.Run(name, func(t *testing.T) {
			l := newLaunch(t)
			l.passDue, l.f.source = c.answer, "https://github.com/example/app"
			l.controller.Grants = nil
			if c.granted {
				l.controller.Grants = []Grant{{Name: "example", Repositories: []string{"example/playbooks"},
					Permissions: map[string]string{"contents": "read"}, Path: filepath.Join(l.f.root, "absent-token")}}
			}
			var out bytes.Buffer
			l.controller.Log = slog.New(slog.NewTextHandler(&out, nil))

			l.run(t, Apply)

			if started := l.box().args != nil; started != c.runs || started && l.box().told()["SEVERINO_HQ_SOURCE_REPOSITORY"] != "example/app" {
				t.Errorf("the pass's container ran: %v, told %v", started, l.box().told())
			}
			line := out.String()
			if strings.Count(line, "\n") != 1 || !strings.Contains(line, "event=host.controller.pass pass=apply") || !strings.Contains(line, c.reason) || c.reason == "" && strings.Contains(line, "reason=") {
				t.Errorf("the pass says %q", line)
			}
			for _, phase := range []string{"due", "prepare", "secrets", "image", "readings", "container", "handoffs", "took"} {
				if got, want := regexp.MustCompile(` `+phase+`=\d`).MatchString(line), c.runs || phase == "due" || phase == "took"; got != want {
					t.Errorf("the line holds %s: %v, want %v: %s", phase, got, want, line)
				}
			}
		})
	}
}

// The document is checked before anything is made for a pass, and again as it
// is copied, under the renderer's lock, so a pass never runs on one refused
// nor holds two generations.
func TestAPassReadsOnlyADocumentCheckedUnderTheLock(t *testing.T) {
	for _, refused := range []int{0, 1, 2} {
		l := newLaunch(t)
		var order []string
		l.controller.Connections = func() error {
			order = append(order, "check")
			if refused != 0 && strings.Count(strings.Join(order, " "), "check") == refused {
				return errors.New("the secret directory must be on tmpfs")
			}
			return nil
		}
		l.controller.Lock = func(context.Context) (func(), error) {
			order = append(order, "lock")
			return func() { order = append(order, "unlock") }, nil
		}

		err := l.controller.Run(context.Background(), Probe)

		if (err == nil) != (refused == 0) || (l.box().args != nil) != (refused == 0) {
			t.Errorf("a document refused at check %d: %v, and %d containers ran", refused, err, len(l.f.ran))
		}
		if want := []string{"check", "lock", "check", "unlock"}; refused != 1 && !slices.Equal(order, want) {
			t.Errorf("the pass went %v, want %v", order, want)
		}
	}
}

// A host without what a pass may be lent lends none of it: docker refuses a
// mount of what is not there, which would stop the pass.
func TestABareHostLendsAPassWhatItHas(t *testing.T) {
	l := newLaunch(t)
	for _, path := range []string{"unit", "roots.pem", "backups", "local"} {
		if err := os.RemoveAll(filepath.Join(l.f.root, path)); err != nil {
			t.Fatal(err)
		}
	}
	// It has the directory of its backups, and nothing in it is an archive.
	put(t, filepath.Join(l.controller.Backups, "severino-hq-notes.txt"), "")
	l.controller.LookPath = func(string) (string, error) { return "", errors.New("absent") }

	for _, pass := range []Pass{Apply, Listen} {
		l.run(t, pass)

		if lost := astray("controller "+pass.String(), l.f.plain(l.box())); len(lost) != 0 {
			t.Errorf("a bare host's %s pass: %v", pass, lost)
		}
		if told := l.box().told(); told["SSL_CERT_FILE"]+told["SEVERINO_BACKUP_ARCHIVE"] != "" {
			t.Errorf("a bare host's %s pass is told of roots or an archive: %v", pass, told)
		}
	}
}

// tailnetDaemon is the socket of a daemon that gives every request answer.
func tailnetDaemon(t *testing.T, answer []byte) string {
	t.Helper()
	// Short, since a socket path is bounded at about a hundred bytes.
	dir, err := os.MkdirTemp("/tmp", "tailnet")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	socket := filepath.Join(dir, "tailscaled.sock")
	listener, err := (&net.ListenConfig{}).Listen(t.Context(), "unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	daemon := &http.Server{ReadHeaderTimeout: time.Minute, Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write(answer)
	})}
	go func() { _ = daemon.Serve(listener) }()
	t.Cleanup(func() { daemon.Close() })
	return socket
}

// Root asks each real filesystem its space and hands the container the
// answer. A mount whose name holds the bar a fact row splits on is left out.
func TestEachFilesystemsSpaceIsMountedAsAReading(t *testing.T) {
	l := newLaunch(t)
	put(t, l.controller.MountTable, "/dev/sda2 / ext4 rw,relatime,errors=remount-ro 0 0\n/dev/sdb1 /srv/example|data ext4 rw 0 0\noverlay /var/lib/docker/overlay2/example/merged overlay rw 0 0\n")

	l.run(t, Probe)

	found, err := lentHeld[runtime.HostFilesystemRecord](t, l, runtime.ResourceKindHostFilesystem)
	if err != nil || len(found) != 1 || found[0].ReadAt == "" || found[0].Mount != "/" || found[0].FreeBytes != 59<<20 || found[0].TotalBytes != 29<<30 {
		t.Errorf("mounted %+v (%v)", found, err)
	}
}

// Root reads the restart flag and asks logind, and hands the container what
// they said, less a package no dpkg name can be.
func TestAWaitingRestartIsMountedAsAReading(t *testing.T) {
	l := newLaunch(t)
	put(t, l.controller.RebootRequired, "*** System restart required ***\n")
	put(t, l.controller.RebootRequired+".pkgs", "linux-image-example\nNot|A package\n")
	l.f.Over(func(c hosttest.Call) (bool, error) {
		if !c.Is("busctl ") {
			return false, nil
		}
		return true, c.Says(`{"type":"(st)","data":["reboot",1893466800000000]}`)
	})

	l.run(t, Probe)

	found, err := lentHeld[runtime.HostRebootRecord](t, l, runtime.ResourceKindHostReboot)
	if err != nil || len(found) != 1 {
		t.Fatalf("mounted %+v (%v)", found, err)
	}
	if reading := found[0]; !reading.Pending || reading.Since != "2029-12-31T18:00:00Z" || !slices.Equal(reading.Packages, []string{"linux-image-example"}) ||
		reading.ScheduledAction != "reboot" || reading.ScheduledAt != "2030-01-01T03:00:00Z" {
		t.Errorf("mounted %+v", reading)
	}
}

func TestReportedIsEveryUnitWithAStateOfItsOwn(t *testing.T) {
	dir := t.TempDir()
	for name, body := range map[string]string{
		"a.service":                    "",
		"job@.service":                 "",
		"a.timer":                      "[Timer]\nUnit=job@one.service\n",
		"b.timer":                      "[Timer]\nUnit=other@one.service\n",
		"a.path":                       "[Path]\nUnit=a.service\n",
		"paths.target.d/10-wants.conf": "[Unit]\nWants=job@two.service  job@.service job@$(id).service a.service\n",
	} {
		put(t, filepath.Join(dir, name), body)
	}
	shipped, _ := Shipped(dir)

	reported, err := Reported(dir, shipped)

	if want := []string{"a.path", "a.service", "a.timer", "b.timer", "job@one.service", "job@two.service"}; err != nil || !slices.Equal(reported, want) {
		t.Errorf("reported %v (%v)", reported, err)
	}
}

// Whatever nft prints, the reading is the one record of two answers and when
// they were read: nothing of the chain's own text reaches HQ.
func FuzzReadFirewall(f *testing.F) {
	bound := []byte("chain input {\n\tiifname \"tailscale0\" tcp dport 8000 accept\n\tiifname != \"tailscale0\" tcp dport 8000 drop\n}\n")
	open := []byte("chain input {\n\ttcp dport 8000 accept\n}\n")
	at := time.Date(2026, 1, 2, 3, 4, 5, 0, time.FixedZone("example", -3600))
	for want, chain := range map[bool][]byte{true: bound, false: open} {
		if reading := ReadFirewall(chain, at); reading.AcceptRequiresInterface != want || reading.ForeignInterfaceDropped != want {
			f.Errorf("%s reads as %+v", chain, reading)
		}
	}
	f.Add(bound)
	f.Add(open)
	f.Add([]byte("chain input {\n\tiifname != \"tailscale0\" drop comment \"\\\"},{\\\"x\\\":1\"\n}\n"))
	f.Fuzz(func(t *testing.T, chain []byte) {
		reading := ReadFirewall(chain, at)
		fixed := runtime.HostFirewallRecord{Record: "interface-binding", Interface: "tailscale0", ReadAt: "2026-01-02T04:04:05Z",
			AcceptRequiresInterface: reading.AcceptRequiresInterface, ForeignInterfaceDropped: reading.ForeignInterfaceDropped}
		if reading != fixed {
			t.Fatalf("read %+v, not one of the fixed records", reading)
		}
	})
}

// Every file a pass is given is the controller's: its certificate state,
// whose links are never followed, and each file of its run, the directory it
// hands work back in open to it alone; and so where the directory of its state
// is reached through a link.
func TestWhatAPassIsGivenIsTheControllers(t *testing.T) {
	t.Run("in place", func(t *testing.T) { givesThePassItsOwn(t, newLaunch(t)) })
	t.Run("through a link", func(t *testing.T) {
		l := newLaunch(t)
		l.f.linked()
		givesThePassItsOwn(t, l)
		if len(l.seeds(t)) != 1 {
			t.Error("the pass made no sealing key through the link")
		}
	})
}

func givesThePassItsOwn(t *testing.T, l *launch) {
	t.Helper()
	put(t, filepath.Join(l.controller.ACME, "certificate", "example", "privkey.pem"), "key")
	// Of the secrets, only what a run killed long ago left is removed.
	web, killed := filepath.Join(l.controller.SecretDir, "web"), filepath.Join(l.controller.SecretDir, "run.killed")
	old := time.Now().Add(-24 * time.Hour)
	if err := errors.Join(os.Mkdir(killed, 0o700), os.Chtimes(killed, old, old), os.Chtimes(web, old, old)); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(t.TempDir(), filepath.Join(l.controller.ACME, "escape")); err != nil {
		t.Fatal(err)
	}
	owned := map[string]bool{}
	l.controller.Owner = func(root *os.Root, name string) error {
		owned[filepath.Join(root.Name(), name)] = true
		return nil
	}
	l.container = func(out string) {
		if info, err := os.Lstat(out); err != nil || info.Mode() != os.ModeDir|0o700 {
			t.Errorf("the out directory is %v (%v)", info, err)
		}
		if err := filepath.WalkDir(filepath.Dir(out), func(path string, _ os.DirEntry, err error) error {
			if !owned[path] {
				t.Errorf("%s is not the controller's", path)
			}
			return err
		}); err != nil {
			t.Error(err)
		}
	}

	l.run(t, Probe)

	if !exists(web) || exists(killed) {
		t.Errorf("the web's secrets are kept: %v; a killed run's: %v", exists(web), exists(killed))
	}
	for _, name := range []string{".", "certificate", "certificate/example", "certificate/example/privkey.pem", "escape"} {
		if !owned[filepath.Join(l.controller.ACME, name)] {
			t.Errorf("%s of the certificate state is not the controller's", name)
		}
	}
}

// The listener runs for days, and the passes that run meanwhile clear what
// killed runs left.
func TestAPassLeavesTheDirectoryOfTheListenerThatRuns(t *testing.T) {
	l := newLaunch(t)
	held := func() []string {
		found, _ := filepath.Glob(filepath.Join(l.controller.SecretDir, "*", localEventsToken))
		return found
	}
	listened := false
	l.f.Over(func(c hosttest.Call) (bool, error) {
		if !c.Is("docker run ") || listened {
			return false, nil
		}
		listened = true
		old := time.Now().Add(-24 * time.Hour)
		for _, token := range held() {
			if err := os.Chtimes(filepath.Dir(token), old, old); err != nil {
				t.Error(err)
			}
		}
		l.run(t, Probe)
		if len(held()) != 1 {
			t.Error("a pass removed the running listener's directory")
		}
		return true, nil
	})

	l.run(t, Listen)

	if !listened || len(held()) != 0 {
		t.Errorf("the listener ran: %v, and left %v", listened, held())
	}
}

// With no events connection there is no socket to hold, and no container: the
// listener stays until it is stopped.
func TestAListenerWithNoEventsConnectionStartsNothing(t *testing.T) {
	l := newLaunch(t)
	l.controller.LocalEvents = ""
	write(t, l.controller.SecretDir, connections.Document{SchemaVersion: connections.SchemaVersion, Connections: []connections.Connection{}})
	stopped, stop := context.WithCancel(context.Background())
	stop()

	if err := l.controller.Run(stopped, Listen); err != nil || l.box().args != nil {
		t.Errorf("a listener with nothing to hold started %v (%v)", l.box().args, err)
	}
}
