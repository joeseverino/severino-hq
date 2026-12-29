package host

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// box is a machine that never ran HQ, and what its programs say of it.
type box struct {
	*fakeHost
	d *Deployer
	// systemd, docker, tailscale and serves are what each program says, ""
	// for one that is not there.
	systemd, docker, tailscale, serves, python string
	// tpm is what systemd-analyze says it can use of one.
	tpm string
	// operator is the account HQ made, which refuses the password it was told
	// to, and given every stdin it was handed.
	operator account
	refuses  string
	given    []string
	// dead is an HQ that never answers its health check, and snap a Docker
	// that is a snap's.
	dead, snap bool
}

const (
	tailnetAddress = "https://box.example.ts.net"
	// dockerSays is `docker info` of one HQ runs on.
	dockerSays = `{"ServerVersion":"29.10.2","Architecture":"x86_64","KernelVersion":"6.12.1-example","SecurityOptions":["name=seccomp,profile=builtin"]}`
	// tailscaleSays is `tailscale status --json` of a machine that is up.
	tailscaleSays = `{"BackendState":"Running","Self":{"DNSName":"box.example.ts.net."},"CertDomains":["box.example.ts.net"]}`
	servesOther   = `{"TCP":{"443":{"HTTPS":true}},"Web":{"box.example.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:3000"}}}}}`
	password      = "sentinel-password"
)

func newBox(t *testing.T) *box {
	t.Helper()
	f := newFakeHost(t)
	f.runners, f.images = nil, map[string]bool{}
	f.rehearsal = rehearsal{}
	if err := errors.Join(os.RemoveAll(f.machine.Lib), os.Remove(f.machine.HostConfig)); err != nil {
		t.Fatal(err)
	}
	b := &box{fakeHost: f, d: newDeployer(f),
		systemd: "systemd 257 (257.9-1)\n+PAM +AUDIT\n", docker: dockerSays, tailscale: tailscaleSays, serves: "{}", python: "Python 3.13.5"}
	b.d.Port = "127.0.0.1:0"
	b.d.Local = func(context.Context) string { return "10.0.0.0/24" }
	b.d.OnTailnet = func() bool { return b.tailscale != "" }
	b.d.Units = dockerUnit{f, &b.snap}
	f.Over(func(c hosttest.Call) (bool, error) {
		says := func(said string) (bool, error) {
			if said == "" {
				return true, c.Fails(c.Args[0] + ": not found")
			}
			return true, c.Says(said)
		}
		switch {
		case c.Line == "systemctl restart "+hostcore.WebUnit:
			b.starts()
		case c.Is("systemctl --version"):
			return says(b.systemd)
		case c.Is("systemd-analyze has-tpm2"):
			return true, c.Exits(4, b.tpm, "")
		case c.Is("docker info "):
			return says(b.docker)
		case c.Is("timedatectl "):
			return says("Etc/Example\n")
		case c.Is("python3 "):
			return says(b.python)
		case c.Is("tailscale status "):
			return says(b.tailscale)
		case c.Is("tailscale serve status "):
			return says(b.serves)
		case c.Is("tailscale serve "):
			b.serves = fmt.Sprintf(`{"TCP":{"443":{"HTTPS":true}},"Web":{"box.example.ts.net:443":{"Handlers":{"/":{"Proxy":%q}}}}}`, c.Args[len(c.Args)-1])
			return true, nil
		case c.Line == "docker inspect --format {{.State.Health.Status}} "+hostcore.Container:
			if b.dead {
				return true, c.Says("starting")
			}
			return true, c.Says("healthy")
		case c.Is("docker exec ") && strings.HasSuffix(c.Line, " first_operator"):
			return true, c.Says(b.signsUp(c.Given()))
		}
		return false, nil
	})
	return b
}

// starts is HQ's first start, which makes its database.
func (b *box) starts() { put(b.t, filepath.Join(b.data(), Database), migratesTo) }

// dockerUnit is the host's systemd, which runs Docker unless it is a snap's.
type dockerUnit struct {
	*fakeHost
	snap *bool
}

func (u dockerUnit) Unit(ctx context.Context, name string) (Unit, error) {
	if name == "docker.service" && !*u.snap {
		return Unit{LoadState: "loaded", ActiveState: "active"}, nil
	}
	return u.fakeHost.Unit(ctx, name)
}

// signsUp is HQ's first_operator.
func (b *box) signsUp(sent string) string {
	b.given = append(b.given, sent)
	var who account
	_ = json.Unmarshal([]byte(sent), &who)
	if who.Password != "" && who.Password == b.refuses {
		return `{"needed": true, "refused": ["This password is too common."]}`
	}
	if b.operator.Name == "" {
		b.operator = who
	}
	return fmt.Sprintf(`{"needed": %t, "refused": []}`, b.operator.Name == "")
}

// unchanged fails where anything of HQ's is on the machine.
func (b *box) unchanged(t *testing.T) {
	t.Helper()
	for _, path := range []string{b.machine.HostConfig, b.machine.Lib, b.machine.ReleasePath(), b.machine.SecretKey} {
		if exists(path) {
			t.Errorf("%s was made", path)
		}
	}
	if b.called("docker pull ") || b.called("tailscale serve --bg") {
		t.Errorf("it went on:\n%s", strings.Join(b.Lines(), "\n"))
	}
}

// A person reads everything the machine lacks at once, each with what puts it
// right, before they are asked anything or anything is changed.
func TestAnInstallNamesEverythingAMachineLacksTogether(t *testing.T) {
	b := newBox(t)
	held, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer held.Close()
	b.d.Port, b.d.FreeBytes = held.Addr().String(), 1<<62
	b.systemd, b.python, b.snap = "systemd 255 (255.4)\n", "", true
	b.docker = `{"ServerVersion":"29.10.2","Architecture":"aarch64","KernelVersion":"5.15.0","SecurityOptions":["name=userns"]}`
	b.tailscale = `{"BackendState":"Running","Self":{"DNSName":"box.example.ts.net."},"CertDomains":null}`
	b.serves = servesOther
	b.tpm = "partial\n-firmware\n+driver\n+system\n+subsystem\n-libraries\n  +libtss2-esys.so.0\n  -libtss2-rc.so.0\n"

	err = b.d.InstallImage(t.Context(), next, "", Place{}, Operator{})

	if err == nil {
		t.Fatal("it was installed")
	}
	for _, fix := range []string{"systemd is 255", "no python3", "libtss2-rc0t64", "snap", "aarch64", "5.15.0", "userns-remap", "MiB are free", b.d.Port, "admin/dns", "serve --https=443 off"} {
		if strings.Count(err.Error(), fix) != 1 {
			t.Errorf("%q is not said once in:\n%v", fix, err)
		}
	}
	b.unchanged(t)

	// Nothing there at all, which each says of itself alone.
	b.systemd, b.docker, b.tailscale, b.tpm = "", "", "", "no\n-firmware\n-driver\n+system\n+subsystem\n-libraries\n"
	err = b.d.InstallImage(t.Context(), next, "", Place{}, Operator{})
	for _, fix := range []string{"no systemd", "docs.docker.com", "sudo tailscale up", "--address https://hq.example.com --network 10.0.0.0/24"} {
		if err == nil || strings.Count(err.Error(), fix) != 1 {
			t.Errorf("%q is not said once in:\n%v", fix, err)
		}
	}
	if strings.Contains(err.Error(), "libtss2") {
		t.Errorf("a machine with no TPM is asked for its library:\n%v", err)
	}
	b.unchanged(t)
}

// One command takes a machine that never ran HQ to an HQ that is healthy,
// served to its tailnet and with its person's account. Run again, it asks and
// changes nothing.
func TestAPersonInstallsHQWithOneCommand(t *testing.T) {
	b := newBox(t)
	b.refuses = "sentinel-common"
	var asked []string
	person := typed(&asked, "", "ana", "sentinel-typo", "sentinel-tyop", "ana", b.refuses, b.refuses, "ana", password, password)

	if err := b.d.InstallImage(t.Context(), next, "", Place{}, person); err != nil {
		t.Fatalf("%v\n%s", err, b.out.String())
	}

	if asked[0] != "HQ's address ["+tailnetAddress+"]: " || len(asked) != 10 {
		t.Errorf("asked %q", asked)
	}
	if b.operator != (account{"ana", password}) {
		t.Errorf("HQ's operator is %+v", b.operator)
	}
	if strings.Contains(b.out.String(), "sentinel") {
		t.Errorf("a password is printed:\n%s", b.out.String())
	}
	if !strings.HasSuffix(b.out.String(), "Open "+tailnetAddress+"\n") {
		t.Errorf("it ends:\n%s", b.out.String())
	}
	// Each step finds what the one before it made, HQ's keys before HQ starts.
	order := []string{"install-programs", signedBy + next, "docker pull " + next, "systemd-sysusers ", signedBy + runnerImage, "docker pull " + runnerImage, setupCall, "tailscale serve --bg ", "docker exec --interactive "}
	for i := range order[1:] {
		b.before(t, order[i], order[i+1])
	}
	kept := func() map[string]string {
		found := map[string]string{"serves": b.serves}
		for _, path := range []string{b.machine.HostConfig, b.machine.ReleasePath(), b.machine.SecretKey, b.machine.SealPublic} {
			if found[filepath.Base(path)] = text(path); text(path) == "" {
				t.Errorf("%s holds nothing", path)
			}
		}
		return found
	}
	before := kept()
	if before["host.json"] != `{"address":"`+tailnetAddress+`","settings":{"DJANGO_TIME_ZONE":"Etc/Example"}}`+"\n" {
		t.Errorf("host.json is %s", before["host.json"])
	}

	b.given, asked = nil, nil
	if err := b.d.InstallImage(t.Context(), next, "", Place{}, typed(&asked)); err != nil {
		t.Fatalf("%v\n%s", err, b.out.String())
	}
	if now := kept(); fmt.Sprint(now) != fmt.Sprint(before) || len(asked) != 0 || strings.Join(b.given, "") != "" {
		t.Errorf("a second run asked %q, handed HQ %q and left %v, not %v", asked, b.given, now, before)
	}
}

// A new server gets HQ as an archive holds it by the same command: no account
// is asked for, and neither a backup nor the tailnet meets an HQ that is still
// empty. An archive that is not taken leaves the server to be installed again,
// and one named where HQ is already changes nothing.
func TestANewServerIsInstalledFromAnArchive(t *testing.T) {
	_, _, archive, seed := used(t)
	b := newBox(t)
	b.keeps("new")
	if err := errors.Join(os.Remove(b.machine.HostConfig), os.MkdirAll(b.volume("media"), 0o755), os.MkdirAll(b.volume("exports"), 0o755), os.MkdirAll(b.machine.ACME, 0o700)); err != nil {
		t.Fatal(err)
	}
	const readied, confirm = " release --restored", "Type restore to go on: "
	b.readies(t, strings.TrimSuffix(seed, ".seed"))
	b.Over(func(c hosttest.Call) (bool, error) {
		switch {
		case strings.HasSuffix(c.Line, readied):
			b.operator = account{Name: "ana"}
		case c.Is("systemctl start " + BackupUnit), c.Is("tailscale serve --bg "):
			if b.holds(t)["database"] != "300|0|0" {
				t.Errorf("%s comes before HQ is restored", c.Line)
			}
		}
		return false, nil
	})

	var asked []string
	if err := b.d.InstallImage(t.Context(), next, archive, Place{}, typed(&asked, "", "no")); err == nil || exists(b.machine.ReleasePath()) {
		t.Fatalf("a restore not confirmed ended %v", err)
	}
	if err := b.d.InstallImage(t.Context(), next, archive, Place{}, typed(&asked, "restore")); err != nil {
		t.Fatalf("%v\n%s", err, b.out.String())
	}

	if !slices.Equal(asked, []string{"HQ's address [" + tailnetAddress + "]: ", confirm, confirm}) || strings.Join(b.given, "") != "" {
		t.Errorf("asked %q, and handed HQ %q", asked, b.given)
	}
	held := b.holds(t)
	if held["database"] != "300|0|0" || held["key"] != "key-one" || held["connections/portainer"] != "token-one" || held["seal/"+seed] == "" || held["acme/certificate/example/privkey.pem"] != "certificate-one" || held["media/receipts/receipt.txt"] != "receipt-proof\n" {
		t.Errorf("the new server holds %q", held)
	}
	if !b.called("systemctl start "+BackupUnit) || !strings.HasSuffix(b.out.String(), "Open "+tailnetAddress+"\n") {
		t.Errorf("it ends:\n%s", b.out.String())
	}

	ran := len(b.Lines())
	if err := b.d.InstallImage(t.Context(), next, archive, Place{}, Operator{}); err == nil || !strings.Contains(err.Error(), "sudo hq-host restore "+archive) {
		t.Errorf("over an HQ in use it ended %v", err)
	}
	for _, line := range b.Lines()[ran:] {
		if !strings.HasPrefix(line, "docker volume inspect ") {
			t.Errorf("over an HQ in use it ran %s", line)
		}
	}
}

// A person whose own proxy serves HQ says its address, and Tailscale is left
// alone, not there at all among the ways. A script hands the account on stdin.
func TestAnInstallBehindAProxyLeavesTailscaleAlone(t *testing.T) {
	b := newBox(t)
	b.tailscale, b.serves = "", ""

	for _, piped := range []string{"ana\n" + password + "\n", ""} {
		if err := b.d.InstallImage(t.Context(), next, "", Place{"https://hq.example.com", "10.0.0.0/24"}, Operator{Piped: strings.NewReader(piped)}); err != nil {
			t.Fatalf("%v\n%s", err, b.out.String())
		}
	}

	if b.called("tailscale ") {
		t.Errorf("Tailscale was asked:\n%s", strings.Join(b.Lines(), "\n"))
	}
	if b.operator != (account{"ana", password}) || !strings.Contains(b.out.String(), "forward https://hq.example.com to http://127.0.0.1:8000") {
		t.Errorf("HQ's operator is %+v, and it says:\n%s", b.operator, b.out.String())
	}
}

// At an address of their own a person says whose devices HQ answers, asked
// again for what would let the internet in. On a tailnet Enter keeps HQ to it.
func TestAPersonNamesTheNetworkTheirProxyServes(t *testing.T) {
	const lets = `"SEVERINO_TRUSTED_NETWORKS":"10.0.0.0/24"`
	for name, c := range map[string]struct {
		tailscale string
		answers   []string
		named     bool
	}{
		"on no tailnet":               {"", []string{"", "lan", "0.0.0.0/0", "10.0.0.0/24"}, true},
		"on a tailnet, a network":     {tailscaleSays, []string{"10.0.0.0/24"}, true},
		"on a tailnet, the tailnet's": {tailscaleSays, []string{""}, false},
	} {
		t.Run(name, func(t *testing.T) {
			b := newBox(t)
			b.tailscale = c.tailscale
			var asked []string

			err := b.d.InstallImage(t.Context(), next, "", Place{Address: "https://hq.example.com"}, typed(&asked, append(c.answers, "ana", password, password)...))

			if err != nil {
				t.Fatalf("%v\n%s", err, b.out.String())
			}
			if held := text(b.machine.HostConfig); strings.Contains(held, lets) != c.named || strings.Contains(held, "NETWORKS") != c.named {
				t.Errorf("host.json is %s", held)
			}
			if len(asked) != len(c.answers)+3 || !strings.Contains(b.out.String(), "This server is on 10.0.0.0/24") {
				t.Errorf("asked %q, saying:\n%s", asked, b.out.String())
			}
		})
	}
}

// One command lets another network in beside those HQ answers, touching
// nothing else of host.json, and restarts HQ on it. Said again it changes
// nothing, and one that would let the internet in is refused.
func TestAnotherNetworkIsLetInWithOneCommand(t *testing.T) {
	f := synced(t)
	d := newDeployer(f)
	before, _ := LoadConfig(f.machine.HostConfig)
	if err := d.Admit(t.Context(), "10.0.0.0/8,0.0.0.0/1"); err == nil || f.called("systemctl restart ") {
		t.Fatalf("half the internet is let in: %v", err)
	}

	if err := d.Admit(t.Context(), "10.0.0.7/24"); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	after, err := LoadConfig(f.machine.HostConfig)
	if lets := after.Settings[networksEnv]; err != nil || lets != tailnetNetworks()+",10.0.0.0/24" {
		t.Errorf("HQ lets in %q: %v", lets, err)
	}
	delete(after.Settings, networksEnv)
	if len(after.Settings) == 0 {
		after.Settings = before.Settings
	}
	if !reflect.DeepEqual(before, after) || !f.called("systemctl restart "+hostcore.WebUnit) {
		t.Errorf("host.json was %+v and is %+v, after:\n%s", before, after, strings.Join(f.Lines(), "\n"))
	}

	restarts := func() int { return strings.Count(strings.Join(f.Lines(), "\n"), "systemctl restart "+hostcore.WebUnit) }
	ran := len(f.setups())
	if err := d.Admit(t.Context(), "10.0.0.0/25"); err != nil || len(f.setups()) != ran || restarts() != 1 {
		t.Errorf("a network let in already ended %v, after %d restarts", err, restarts())
	}

	// A run cut off before the restart leaves host.json naming a network HQ was
	// never told, and the same command finishes it.
	f.told = AddressEnv + "=https://hq.example.com\n"
	if err := d.Admit(t.Context(), "10.0.0.0/24"); err != nil || restarts() != 2 || !strings.Contains(f.told, "10.0.0.0/24") {
		t.Errorf("a run cut off ended %v, with HQ told %q", err, f.told)
	}
}

// A network that cannot be let in leaves host.json as it was and HQ serving on
// it, whether the setup failed or HQ did not come back.
func TestANetworkThatFailsIsTakenBack(t *testing.T) {
	const restart = "systemctl restart " + hostcore.WebUnit
	for _, fails := range []string{setupCall, restart} {
		f := synced(t)
		before := text(f.machine.HostConfig)
		f.fail = []string{fails}
		f.on = map[string]func(){restart: func() { f.told = "" }, setupCall: func() { f.failSays += "again " }}

		if err := newDeployer(f).Admit(t.Context(), "10.0.0.0/24"); err == nil {
			t.Errorf("%s failed, and the network is let in", fails)
		}

		if held := text(f.machine.HostConfig); held != before {
			t.Errorf("%s failed, and host.json is %s", fails, held)
		}
		if setups := len(f.setups()); setups != 2 || fails == restart && strings.Count(strings.Join(f.Lines(), "\n"), restart) != 2 {
			t.Errorf("%s failed, and HQ was not set up again on what it had:\n%s", fails, strings.Join(f.Lines(), "\n"))
		}
		log := filepath.Join(f.machine.LogDir, SetupLog+".log")
		if fails == setupCall && (text(log) != "again " || !strings.Contains(f.out.String(), "'sudo less "+log+"'")) {
			t.Errorf("why it failed is in %q, and it says:\n%s", text(log), f.out.String())
		}
	}
}

// A setting the 1Password item gives HQ is refused in host.json before
// anything is written, since the renderer would refuse the two from then on.
func TestANetworkTheItemNamesIsRefusedWhereItStands(t *testing.T) {
	f := synced(t)
	d := newDeployer(f)
	before := text(f.machine.HostConfig)
	put(t, f.machine.AppEnv, appEnv+networksEnv+"='10.0.1.0/24'\n")

	file := filepath.Join(t.TempDir(), "host.json")
	put(t, file, strings.Replace(hostJSON, "{", `{"settings": {"SEVERINO_TRUSTED_NETWORKS": "10.0.0.0/24"},`, 1))

	for _, err := range []error{d.Admit(t.Context(), "10.0.0.0/24"), d.Configure(t.Context(), file)} {
		if err == nil || !strings.Contains(err.Error(), networksEnv) || !strings.Contains(err.Error(), "example env") {
			t.Errorf("it ended %v", err)
		}
	}
	if text(f.machine.HostConfig) != before || len(f.setups()) != 0 {
		t.Errorf("something was changed:\n%s", strings.Join(f.Lines(), "\n"))
	}
}

// What an install refuses leaves the machine as it was.
func TestAnInstallRefusesWhatIsNotAReleaseOrAnAddress(t *testing.T) {
	const older = "ghcr.io/joeseverino/severino-hq@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	for name, c := range map[string]struct {
		image, address, network, piped string
		change                         func(*box)
		why                            string
	}{
		"another repository's image": {image: strings.Replace(next, "joeseverino", "someone-else", 1), why: "not a digest-pinned reference"},
		"a tag":                      {image: "ghcr.io/joeseverino/severino-hq:latest", why: "not a digest-pinned reference"},
		"an unsigned image":          {image: next, piped: "ana\n" + password, change: func(b *box) { b.fail = []string{signedBy} }, why: "is not signed"},
		"an address with a path":     {image: next, address: "https://hq.example.com/hq", why: "address must be"},
		"a network of the internet":  {image: next, address: "https://hq.example.com", network: "10.0.0.0/24,0.0.0.0/0", why: "let the internet in"},
		"no way in at all":           {image: next, address: "https://hq.example.com", change: func(b *box) { b.tailscale = "" }, why: "--network 10.0.0.0/24"},
		"no account to make":         {image: next, why: "name and password"},
	} {
		t.Run(name, func(t *testing.T) {
			b := newBox(t)
			if c.change != nil {
				c.change(b)
			}

			err := b.d.InstallImage(t.Context(), c.image, "", Place{c.address, c.network}, Operator{Piped: strings.NewReader(c.piped)})

			if err == nil || !strings.Contains(err.Error(), c.why) {
				t.Errorf("ended %v", err)
			}
			b.unchanged(t)
		})
	}
	// A host that runs a release takes a later one as a deploy does, and none
	// before it, whoever asks.
	for built, goes := range map[string]bool{"2030-01-02T03:04:05Z": false, "2030-01-02T03:04:07Z": true} {
		f := released(t)
		put(t, filepath.Join(f.data(), Database), migratesFrom)
		f.files = map[string]map[string]string{running: {ExtensionLock: lockOf()}, older: {ExtensionLock: lockOf()}}
		f.built = map[string]string{older: built}

		err := newDeployer(f).InstallImage(t.Context(), older, "", Place{}, Operator{})

		if (err == nil) != goes || (f.handed != nil) != goes {
			t.Errorf("one built %s ended %v, handed over: %t", built, err, f.handed != nil)
		}
	}
}

// A first install that failed leaves neither its release nor its address, so a
// later release, or a mistyped address put right, is installed in its place and
// not deployed over it. One cut off leaves what it wrote, and is finished by a
// later release too, once the address it wrote is put right.
func TestAFirstInstallThatFailedIsDoneAgain(t *testing.T) {
	const later = "ghcr.io/joeseverino/severino-hq@" + digest
	person := func() Operator { return Operator{Piped: strings.NewReader("ana\n" + password)} }
	begin := func(t *testing.T, b *box) error {
		return b.d.InstallImage(t.Context(), next, "", Place{Address: "https://mistyped.example.com"}, person())
	}
	finish := func(t *testing.T, b *box) {
		t.Helper()
		b.dead, b.fail, b.on = false, nil, nil
		if err := b.d.InstallImage(t.Context(), later, "", Place{Address: "https://hq.example.com"}, person()); err != nil {
			t.Fatalf("%v\n%s", err, b.out.String())
		}
		if !strings.Contains(b.told, "https://hq.example.com") || strings.TrimSpace(text(b.machine.ReleasePath())) != later || b.operator.Name != "ana" || b.handed != nil {
			t.Errorf("it runs %q for %q, told %q", text(b.machine.ReleasePath()), b.operator.Name, b.told)
		}
	}
	for name, served := range map[string]bool{"before HQ served": false, "once HQ served": true} {
		t.Run(name, func(t *testing.T) {
			b := newBox(t)
			b.dead, b.fail = !served, []string{setupCall}
			if served {
				b.on = map[string]func(){setupCall: b.starts}
			}
			if begin(t, b) == nil {
				t.Fatal("a failed setup installed")
			}
			if exists(b.machine.ReleasePath()) || exists(b.machine.HostConfig) {
				t.Errorf("it left the release %q and host.json %q", text(b.machine.ReleasePath()), text(b.machine.HostConfig))
			}
			finish(t, b)
		})
	}
	// The runner's image is pulled between the release's record and host.json.
	for _, at := range []string{"docker pull " + runnerImage, setupCall} {
		t.Run("cut off at "+at, func(t *testing.T) {
			b := newBox(t)
			b.on = map[string]func(){at: func() { panic("cut off") }}
			func() {
				defer func() { _ = recover() }()
				_ = begin(t, b)
			}()
			b.on = nil
			if wrote := text(b.machine.HostConfig); wrote != "" {
				err := b.d.InstallImage(t.Context(), later, "", Place{Address: "https://hq.example.com"}, person())
				if err == nil || !strings.Contains(err.Error(), "change that file") {
					t.Errorf("another address after a cut-off run ended %v", err)
				}
				put(t, b.machine.HostConfig, strings.Replace(wrote, "mistyped", "hq", 1))
			}
			finish(t, b)
		})
	}
}
