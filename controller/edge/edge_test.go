package edge

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"errors"
	"io/fs"
	"maps"
	"math/big"
	"net"
	"os"
	"os/user"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

var now = time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)

const (
	reloads   = "docker exec caddy caddy reload --config /etc/caddy/Caddyfile --force"
	asksState = "docker ps --quiet --filter name=^caddy$ --filter status=running"
)

// edge is a receiver whose paths live in one directory and whose programs
// answer here.
type edge struct {
	host hosttest.Programs
	Receiver
	t   *testing.T
	dir string
	// adapted is the config Caddy adapts, unit what systemctl says of the
	// firewall and scheduled what logind says of a restart.
	adapted, unit, scheduled string
	// stopped is whether Caddy's container does not run.
	stopped bool
	// fail is the call that fails, by how many ran before it.
	fail map[int]bool
}

func newEdge(t *testing.T) *edge {
	t.Helper()
	e := &edge{t: t, dir: t.TempDir(), unit: "active\n", scheduled: `{"type":"(st)","data":["",18446744073709551615]}`, fail: map[int]bool{}}
	e.host.Answer = e.answer
	e.Receiver = Receiver{
		CertDir:        e.dir,
		LockFile:       filepath.Join(t.TempDir(), "lock"),
		UID:            os.Getuid(),
		GID:            os.Getgid(),
		Group:          user.LookupGroupId,
		Command:        e.host.Command,
		RebootRequired: filepath.Join(e.dir, "reboot-required"),
		Born:           func(string) (time.Time, error) { return now.Add(-48 * time.Hour), nil },
		Now:            func() time.Time { return now },
		Addresses:      func() ([]net.Addr, error) { return nil, nil },
	}
	return e
}

func (e *edge) answer(c hosttest.Call) error {
	switch {
	case e.fail[len(e.host.Lines())-1]:
		return c.Exits(3, "", "example: it failed\n")
	case c.Line == asksState && !e.stopped:
		return c.Says("4c01db0b339c\n")
	case e.stopped && c.Is("docker exec"):
		return c.Fails("Error response from daemon: container is not running\n")
	case c.Line == "docker exec caddy caddy adapt --config /etc/caddy/Caddyfile":
		return c.Says(e.adapted)
	case c.Is("docker exec caddy cat "):
		return c.Says(e.read(c.Args[4]))
	case c.Line == "systemctl is-active nftables" && e.unit != "active\n":
		return c.Exits(3, e.unit, "")
	case c.Line == "systemctl is-active nftables":
		return c.Says(e.unit)
	case c.Line == strings.Join(hostcore.ScheduledShutdown, " "):
		return c.Says(e.scheduled)
	case !c.Is(reloads, asksState):
		e.t.Errorf("ran %s", c.Line)
	}
	return nil
}

// run is one invocation's exit status and output.
func (e *edge) run(stdin string, args ...string) (int, string, string) {
	var stdout, stderr bytes.Buffer
	code := e.Run(e.t.Context(), args, strings.NewReader(stdin), &stdout, &stderr)
	return code, stdout.String(), stderr.String()
}

func (e *edge) read(path string) string {
	data, err := os.ReadFile(path)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		e.t.Error(err)
	}
	return string(data)
}

func (e *edge) write(name, body string) {
	e.t.Helper()
	if err := os.WriteFile(filepath.Join(e.dir, name), []byte(body), 0o600); err != nil {
		e.t.Fatal(err)
	}
}

func (e *edge) installs(pair certificatePair) {
	e.t.Helper()
	e.write(Fullchain, pair.chain)
	e.write(PrivateKey, pair.key)
}

// stands is every file of the edge, by name.
func (e *edge) stands() map[string]string {
	held := map[string]string{}
	entries, _ := os.ReadDir(e.dir)
	for _, entry := range entries {
		held[entry.Name()] = e.read(filepath.Join(e.dir, entry.Name()))
	}
	return held
}

// certificatePair is a self-signed leaf for a name and its key, as PEM.
type certificatePair struct{ chain, key string }

func (p certificatePair) bundle() string { return string(Bundle([]byte(p.chain), []byte(p.key))) }

func issue(t testing.TB, name string, notAfter time.Time) certificatePair {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: name}, DNSNames: []string{name},
		NotBefore: notAfter.Add(-48 * time.Hour), NotAfter: notAfter,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	private, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	return certificatePair{
		chain: string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})),
		key:   string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: private})),
	}
}

func TestAnOperationNotNamedIsRefusedBeforeAnythingRuns(t *testing.T) {
	for _, args := range [][]string{{"rm-rf"}, {}, {""}, {"routes", "extra"}, {"routes "}, {"ROUTES"}, {"deploy;id"}, {"certificate"}, {CheckSites + " /etc"}} {
		e := newEdge(t)
		code, out, said := e.run("body", args...)
		if code != refused || out != "" || !strings.Contains(said, "v"+Version) || len(e.host.Lines()) != 0 {
			t.Errorf("%q exits %d, printed %q and %q, ran %v", args, code, out, said, e.host.Lines())
		}
	}
}

// Each operation that writes puts its files in place whole, with their modes,
// where one operation at a time may; one that fails at any program it
// runs, or is handed what Caddy would refuse or serve wrongly, leaves every
// file as it was, reloaded where Caddy had been asked to take the new one.
func TestAnEdgeTakesAWholeChangeOrNone(t *testing.T) {
	old, fresh := issue(t, "old.example.test", now.Add(24*time.Hour)), issue(t, "new.example.test", now.Add(24*time.Hour))
	other, expired := issue(t, "other.example.test", now.Add(24*time.Hour)), issue(t, "expired.example.test", now.Add(-time.Hour))
	start := func(t *testing.T) *edge {
		e := newEdge(t)
		e.installs(old)
		return e
	}
	for operation, c := range map[string]struct {
		body    string
		changes map[string]string
		modes   map[string]fs.FileMode
		runs    []string
		refuses map[string]string
	}{
		OperationDeploy: {
			body:    fresh.bundle(),
			changes: map[string]string{Fullchain: fresh.chain, PrivateKey: fresh.key},
			modes:   map[string]fs.FileMode{Fullchain: 0o644, PrivateKey: 0o600},
			runs:    []string{asksState, reloads},
			refuses: map[string]string{
				"a key that does not match the certificate": certificatePair{fresh.chain, other.key}.bundle(),
				"unparsable input":                          certificatePair{"not a certificate\n", "not a key\n"}.bundle(),
				"empty files":                               certificatePair{}.bundle(),
				"an expired certificate":                    expired.bundle(),
				"no body":                                   "",
				"a body that is not a tar":                  "fullchain.pem privkey.pem",
				"a third file":                              tarOf(t, regular(Fullchain), regular(PrivateKey), regular("extra.pem")),
				"a file named twice":                        tarOf(t, regular(Fullchain), regular(PrivateKey), regular(PrivateKey)),
				"a link in place of the key":                tarOf(t, regular(Fullchain), linkedKey),
				"a path beside the name":                    tarOf(t, regular("./"+Fullchain), regular(PrivateKey)),
				"a body past the limit":                     fresh.bundle() + strings.Repeat("\x00", MaxBody),
			},
		},
	} {
		t.Run(operation, func(t *testing.T) {
			e := start(t)
			want := e.stands()
			maps.Copy(want, c.changes)
			if code, _, said := e.run(c.body, operation); code != 0 || !maps.Equal(e.stands(), want) || !slices.Equal(e.host.Lines(), c.runs) {
				t.Fatalf("exit %d: %s\nran %v and holds %v", code, said, e.host.Lines(), e.stands())
			}
			for name, mode := range c.modes {
				if info, err := os.Stat(filepath.Join(e.dir, name)); err != nil || info.Mode().Perm() != mode {
					t.Errorf("%s is %v (%v), want %v", name, info.Mode(), err, mode)
				}
			}
			for at, call := range c.runs {
				e := start(t)
				before := e.stands()
				e.fail[at] = true
				code, _, said := e.run(c.body, operation)
				ran := e.host.Lines()
				if code == 0 || !maps.Equal(e.stands(), before) || !strings.Contains(said, "it failed") {
					t.Errorf("a failed %s exits %d, holds %v: %s", call, code, e.stands(), said)
				}
				if call == reloads && !slices.Equal(ran[at:], []string{reloads, reloads}) || call != reloads && len(ran) != at+1 {
					t.Errorf("a failed %s said %q and ran %v", call, said, ran)
				}
			}
			for name, body := range c.refuses {
				e := start(t)
				before := e.stands()
				if code, _, said := e.run(body, operation); code == 0 || said == "" || !maps.Equal(e.stands(), before) || len(e.host.Lines()) != 0 {
					t.Errorf("%s exits %d, said %q and ran %v", name, code, said, e.host.Lines())
				}
			}
		})
	}

	// Another operation is writing.
	e := start(t)
	release, err := e.alone(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	before := e.stands()
	var out bytes.Buffer
	if code := e.Run(ended(t), []string{OperationDeploy}, strings.NewReader(fresh.bundle()), &out, &out); code == 0 || !maps.Equal(e.stands(), before) {
		t.Errorf("a deploy beside another exits %d and left %v: %s", code, e.stands(), out.String())
	}
}

// A server gets its first pair before Caddy first starts, and says so. A Caddy
// that runs on its own certificates is as well without one, and what it will
// not load leaves it with none.
func TestAServersFirstPairWaitsForCaddy(t *testing.T) {
	first := issue(t, "new.example.test", now.Add(24*time.Hour))
	e := newEdge(t)
	e.stopped = true
	const state = `{"version":"` + Version + `","running":false}`
	const none = `{"version":"` + Version + `","running":false,"installed":{"caddyfile":"","sites":""}}`
	for operation, want := range map[string]string{OperationPreflight: state, OperationRoutes: none, OperationSnapshot: ""} {
		if code, out, said := e.run("", operation); code != 0 || strings.TrimSpace(out) != want {
			t.Errorf("%s exits %d, printed %q: %s", operation, code, out, said)
		}
	}
	code, out, said := e.run(first.bundle(), OperationDeploy)
	var deployed Deployed
	if err := json.Unmarshal([]byte(out), &deployed); code != 0 || err != nil || deployed != (Deployed{Version, false}) ||
		!maps.Equal(e.stands(), map[string]string{Fullchain: first.chain, PrivateKey: first.key}) {
		t.Errorf("exit %d, printed %q and holds %v: %s", code, out, e.stands(), said)
	}

	e = newEdge(t)
	if code, out, said := e.run("", OperationPreflight); code != 0 {
		t.Errorf("a running Caddy with no pair exits %d, printed %q: %s", code, out, said)
	}
	e.fail[len(e.host.Lines())+1] = true
	if code, out, said := e.run(first.bundle(), OperationDeploy); code == 0 || out != "" || len(e.stands()) != 0 || !strings.Contains(said, "it failed") {
		t.Errorf("a first pair Caddy refuses exits %d, printed %q and left %v: %s", code, out, e.stands(), said)
	}
}

// ended is a context that is over.
func ended(t *testing.T) context.Context {
	ctx, stop := context.WithCancel(t.Context())
	stop()
	return ctx
}

// tarOf is a tar of these headers, each regular file holding four bytes.
func tarOf(t testing.TB, headers ...tar.Header) string {
	t.Helper()
	var buffer bytes.Buffer
	archive := tar.NewWriter(&buffer)
	for _, header := range headers {
		header.Mode, header.Format = 0o600, tar.FormatUSTAR
		if err := archive.WriteHeader(&header); err != nil {
			t.Fatal(err)
		}
		_, _ = archive.Write([]byte("data")[:header.Size])
	}
	_ = archive.Close()
	return buffer.String()
}

func regular(name string) tar.Header { return tar.Header{Name: name, Typeflag: tar.TypeReg, Size: 4} }

var linkedKey = tar.Header{Name: PrivateKey, Typeflag: tar.TypeSymlink, Linkname: "/etc/shadow"}

// Each operation that reads prints the one thing it names: what an edge
// serves is public, so no reading but the snapshot carries a key.
func TestEachReadingIsWhatItNames(t *testing.T) {
	leaf, second := issue(t, "new.example.test", now.Add(24*time.Hour)), issue(t, "preview.example.test", now.Add(24*time.Hour))
	issuer := issue(t, "issuer.example.test", now.Add(48*time.Hour))
	installed := certificatePair{leaf.chain + issuer.chain, leaf.key}
	e := newEdge(t)
	e.installs(installed)
	e.write("second.pem", second.chain+second.key)
	loads := func(names ...string) string {
		files := []any{}
		for _, name := range names {
			files = append(files, map[string]any{"certificate": filepath.Join(e.dir, name), "key": filepath.Join(e.dir, name)})
		}
		config, _ := json.Marshal(map[string]any{"apps": map[string]any{"tls": map[string]any{"certificates": map[string]any{"load_files": files}}}})
		return string(config)
	}
	// Two sites may load one file, and each leaf is told once.
	e.adapted = loads(Fullchain, "second.pem", "second.pem")
	running := `{"version":"` + Version + `","running":true`
	for operation, want := range map[string]string{
		OperationVersion: Version + "\n", OperationPreflight: running + "}\n", OperationSnapshot: installed.bundle(),
		OperationRoutes:       running + `,"installed":{"caddyfile":"","sites":""},` + e.adapted[1:],
		OperationCertificates: leaf.chain + second.chain,
	} {
		if code, out, said := e.run("", operation); code != 0 || out != want {
			t.Errorf("%s exits %d, printed %q: %s", operation, code, out, said)
		}
	}

	e.adapted = `{"apps":{}}`
	if code, out, _ := e.run("", OperationCertificates); code == 0 || out != "" {
		t.Errorf("a Caddy that loads no file exits %d, printed %q", code, out)
	}
	e.fail[len(e.host.Lines())] = true
	if code, out, said := e.run("", OperationPreflight); code == 0 || out != "" || !strings.Contains(said, "it failed") {
		t.Errorf("a preflight Docker does not answer exits %d, printed %q: %s", code, out, said)
	}
	e.write(PrivateKey, "")
	if code, _, _ := e.run("", OperationPreflight); code == 0 {
		t.Error("an empty key passed the preflight")
	}
	if err := os.Remove(filepath.Join(e.dir, PrivateKey)); err != nil {
		t.Fatal(err)
	}
	if code, _, _ := e.run("", OperationPreflight); code == 0 {
		t.Error("a certificate with no key passed the preflight")
	}
}

func TestPerimeterReportsTheFirewallUnitAndPublicAddresses(t *testing.T) {
	interfaces := []net.Addr{}
	for _, cidr := range []string{"127.0.0.1/8", "10.0.0.5/8", "172.16.0.1/12", "172.31.9.9/16", "192.168.0.0/16", "169.254.1.1/16",
		"100.64.0.1/10", "100.127.255.1/10", "198.51.100.20/24", "::1/128", "2001:db8::1/64", "203.0.113.7/24"} {
		ip, network, err := net.ParseCIDR(cidr)
		if err != nil {
			t.Fatal(err)
		}
		network.IP = ip
		interfaces = append(interfaces, network)
	}
	for _, c := range []struct {
		says, unit string
		err        error
		public     string
	}{
		{"active\n", "active", nil, "198.51.100.20,203.0.113.7"},
		{"inactive\n", "inactive", nil, "198.51.100.20,203.0.113.7"},
		{"", "unknown", nil, "198.51.100.20,203.0.113.7"},
		{"active\n", "active", errors.New("no netlink"), ""},
	} {
		e := newEdge(t)
		e.unit = c.says
		e.Addresses = func() ([]net.Addr, error) { return interfaces, c.err }
		code, out, said := e.run("", OperationPerimeter)
		var reading map[string]string
		if err := json.Unmarshal([]byte(out), &reading); code != 0 || err != nil {
			t.Fatalf("exit %d (%v): %s", code, err, said)
		}
		if want := (map[string]string{"version": Version, "record": "perimeter", "firewall_unit": c.unit, "public_addresses": c.public, "read_at": "2026-06-01T12:00:00Z"}); !maps.Equal(reading, want) {
			t.Errorf("a unit that says %q reads %v", c.says, reading)
		}
	}
}

// What a restart waits on is hostcore's to read (ReadReboot); the edge asks
// logind for the one property, and says why where it does not answer.
func TestRebootIsWhetherTheMachineWaitsOnARestart(t *testing.T) {
	e := newEdge(t)
	e.write("reboot-required", "*** System restart required ***\n")
	e.write("reboot-required.pkgs", "libc6\n")
	e.scheduled = `{"type":"(st)","data":["reboot",1780372800000000]}`
	code, out, said := e.run("", OperationReboot)
	var reading Reboot
	if err := json.Unmarshal([]byte(out), &reading); code != 0 || err != nil {
		t.Fatalf("exit %d (%v): %s", code, err, said)
	}
	want := Reboot{Version, hostcore.RebootReading{ReadAt: "2026-06-01T12:00:00Z", Pending: true, Since: "2026-05-30T12:00:00Z",
		Packages: []string{"libc6"}, ScheduledAction: "reboot", ScheduledAt: "2026-06-02T04:00:00Z"}}
	if !reflect.DeepEqual(reading, want) {
		t.Errorf("reading %+v, want %+v", reading, want)
	}
	e.fail[1] = true
	if code, out, said := e.run("", OperationReboot); code == 0 || out != "" || !strings.Contains(said, "it failed") {
		t.Errorf("a silent logind exits %d, printed %q: %s", code, out, said)
	}
}

// A deploy's body is whatever the caller sent. It is refused with one of the
// bundle's own errors, or it is exactly a chain and a key, the two the
// bundle the edge would build from them holds again.
func FuzzReadBundle(f *testing.F) {
	for _, body := range []string{
		issue(f, "new.example.test", now.Add(24*time.Hour)).bundle(), certificatePair{}.bundle(), "fullchain.pem privkey.pem",
		tarOf(f, regular(Fullchain), regular(PrivateKey), regular("extra.pem")), tarOf(f, regular(Fullchain), regular(PrivateKey), regular(PrivateKey)),
		tarOf(f, regular(Fullchain), linkedKey), tarOf(f, regular("./"+Fullchain), regular(PrivateKey)),
	} {
		f.Add([]byte(body))
	}
	f.Fuzz(func(t *testing.T, payload []byte) {
		fullchain, privateKey, err := ReadBundle(payload)
		if err != nil {
			if !errors.Is(err, ErrBundleInvalid) && !errors.Is(err, ErrBundleUnexpected) && !errors.Is(err, ErrBundleIncomplete) {
				t.Fatalf("an untyped refusal: %v", err)
			}
			return
		}
		if len(fullchain)+len(privateKey) > len(payload) {
			t.Fatal("read more than the payload holds")
		}
		again, key, err := ReadBundle(Bundle(fullchain, privateKey))
		if err != nil || !bytes.Equal(again, fullchain) || !bytes.Equal(key, privateKey) {
			t.Fatalf("the pair read does not bundle back to itself: %v", err)
		}
	})
}
