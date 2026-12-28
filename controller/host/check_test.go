package host

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// shownAt is what docker inspect shows of a web at hostJSON's address.
const shownAt = AddressEnv + "=https://hq.example.com "

// checkHost is a deploy host as the previous release left it, answering a
// check the way systemd and sudo would.
type checkHost struct {
	hosttest.Programs
	t       *testing.T
	checker *Checker
	out     bytes.Buffer
	// verify is what `sudo -n hq-host verify` prints and whether it passed;
	// password makes sudo ask for one instead.
	verify    string
	verifyErr bool
	password  bool
	// drift and probe are the drift unit's and the sign probe's last runs,
	// as systemd states them; zero when it has none. A probe defaults to a
	// run since the install with nothing to say, a host with neither a TPM
	// nor a signer.
	drift, probe Unit
	// groups are each signer account's groups; account fails its lookup.
	groups  []string
	account error
	// tables and table are what root's nft lists; nftDenied makes sudo ask
	// for a password instead.
	tables, table string
	nftDenied     bool
	// web is what docker inspect shows of the running web's key holder, as
	// webKeyShown prints it; webGone fails the inspect.
	web     string
	webGone bool
	// health is what docker last heard of HQ's health, and renderer how the
	// renderer's last run left its unit.
	health   string
	renderer Unit
	// workerd is what the installed workerd says its version is.
	workerd string
	// booted is how a copy's first boot left its unit.
	booted Unit
}

func newCheckHost(t *testing.T) *checkHost {
	t.Helper()
	root := t.TempDir()
	h := &checkHost{t: t, health: "healthy", verify: "The host is its release.", probe: ranAt(time.Now().Add(time.Minute), true),
		groups: []string{"signer", TPMGroup},
		tables: "table inet host_filter\ntable ip filter\ntable inet " + EgressTable + "\n",
		// nft lists with a tab per level and wraps a long set.
		table:   strings.Replace(EgressRules(), "100.64.0.0/10, ", "100.64.0.0/10,\n\t\t\t\t     ", 1),
		web:     shownAt + ClientKeyEnv + "=" + ClientKeyInTPM + filepath.Join(SignSocketTarget, SignSocketName) + " mounted",
		workerd: WorkerdReports}
	lib := filepath.Join(root, "lib")
	config := filepath.Join(root, "host.json")
	put(t, config, hostJSON)
	h.Answer = h.answer
	h.checker = &Checker{
		Lib: lib, RootUID: uint32(os.Getuid()),
		Command: h.Command, Units: h, Out: &h.out,
		SignKeys: filepath.Join(root, "keys"), SignSockets: filepath.Join(root, "sockets"),
		Account:    func(string) (uint32, []string, error) { return uint32(os.Getuid()), h.groups, h.account },
		GroupID:    func(string) (uint32, error) { return uint32(os.Getgid()), nil },
		HostConfig: config, Workerd: filepath.Join(root, "workerd", "workerd"), State: filepath.Join(root, "state"), OnTailnet: func() bool { return true },
	}
	h.installWorkerd([]byte("the pinned workerd"))
	for _, caller := range SignCallers {
		h.dir(filepath.Join(root, "keys", caller), 0o700)
		h.dir(filepath.Join(root, "sockets", caller), 0o750)
	}
	for _, path := range []string{"deploy/bin/hq-host", ".source"} {
		h.file(filepath.Join(lib, path), 0o755)
	}
	return h
}

// installWorkerd puts program where the install would, with the record it
// writes beside it.
func (h *checkHost) installWorkerd(program []byte) {
	h.t.Helper()
	put(h.t, h.checker.Workerd, string(program))
	h.open(h.checker.Workerd, 0o755)
	sum := sha256.Sum256(program)
	record, _ := json.Marshal(WorkerdInstalled{Integrity: WorkerdIntegrity, SHA256: hex.EncodeToString(sum[:])})
	put(h.t, h.checker.Workerd+".release", string(record))
}

// file and dir make path with mode, whatever the umask.
func (h *checkHost) file(path string, mode os.FileMode) {
	h.t.Helper()
	put(h.t, path, "")
	h.open(path, mode)
}

func (h *checkHost) dir(path string, mode os.FileMode) {
	h.t.Helper()
	if err := os.MkdirAll(path, mode); err != nil {
		h.t.Fatal(err)
	}
	h.open(path, mode)
}

func (h *checkHost) open(path string, mode os.FileMode) {
	h.t.Helper()
	if err := os.Chmod(path, mode); err != nil {
		h.t.Fatal(err)
	}
}

func (h *checkHost) link(to, path string) {
	h.t.Helper()
	if err := errors.Join(os.Remove(path), os.Symlink(to, path)); err != nil {
		h.t.Fatal(err)
	}
}

func (h *checkHost) Unit(_ context.Context, name string) (Unit, error) {
	return map[string]Unit{FirstBootUnit: h.booted, DriftUnit: h.drift, SecretsUnit: h.renderer, SignProbeOf(SignWeb): h.probe, SignProbeOf(SignController): h.probe}[name], nil
}

func (h *checkHost) Loaded(context.Context, string) ([]string, error) { return nil, nil }

func (h *checkHost) answer(c hosttest.Call) error {
	switch {
	case c.Args[0] == "sudo" && c.Args[1] != "-n":
		h.t.Errorf("a sudo that could prompt: %s", c.Line)
	case c.Is("systemd-id128 "):
		return c.Says("here\n")
	case c.Args[0] == h.checker.Workerd:
		return c.Says(h.workerd + "\n")
	case c.Is("docker inspect --format ") && h.webGone:
		return c.Fails("Error: No such object: severino-hq\n")
	case c.Is("docker inspect --format {{.State.Health.Status}} "):
		return c.Says(h.health + "\n")
	case c.Is("docker inspect --format "):
		return c.Says(h.web + "\n")
	case c.Is("sudo -n nft list") && h.nftDenied, strings.HasSuffix(c.Line, "/deploy/bin/hq-host verify") && h.password:
		return c.Fails("sudo: a password is required\n")
	case c.Line == "sudo -n nft list tables":
		return c.Says(h.tables)
	case c.Line == "sudo -n nft list table inet "+EgressTable:
		return c.Says(h.table)
	case strings.HasSuffix(c.Line, "/deploy/bin/hq-host verify") && h.verifyErr:
		return c.Exits(1, h.verify, "")
	case strings.HasSuffix(c.Line, "/deploy/bin/hq-host verify"):
		return c.Says(h.verify)
	}
	h.t.Errorf("ran %s", c.Line)
	return c.Exits(127, "", "")
}

func (h *checkHost) check(want int) string {
	h.t.Helper()
	if got := h.checker.Check(context.Background()); got != want {
		h.t.Fatalf("exit %d, want %d:\n%s", got, want, h.out.String())
	}
	return h.out.String()
}

func (h *checkHost) says(out, want string) {
	h.t.Helper()
	if !strings.Contains(out, want) {
		h.t.Errorf("output lacks %q:\n%s", want, out)
	}
}

// ranAt is a unit's run that started at started and passed or not.
func ranAt(started time.Time, passed bool) Unit {
	result := "success"
	if !passed {
		result = "exit-code"
	}
	return Unit{ActiveState: "inactive", Result: result, ConditionResult: true, ExecMainStart: started, ExecMainExit: started.Add(time.Minute)}
}

func (h *checkHost) lib(path string) string { return filepath.Join(h.checker.Lib, path) }

// signKeys and signSockets are the web signer's directories, which the check
// holds as it does every caller's.
func (h *checkHost) signKeys() string    { return filepath.Join(h.checker.SignKeys, SignWeb) }
func (h *checkHost) signSockets() string { return filepath.Join(h.checker.SignSockets, SignWeb) }

// A host as its release left it is ready, each thing checked said in a line.
func TestACurrentHostIsReady(t *testing.T) {
	h := newCheckHost(t)

	out := h.check(CheckReady)

	for _, line := range []string{"HQ answers its health check", "the host is the release it runs, the runner's sudo rules with it",
		h.lib("deploy/bin/hq-host") + " is root's alone",
		h.checker.Workerd + " is workerd " + WorkerdVersion, "the Renovate egress table is the one hq-host renders",
		SignerOf(SignWeb) + " is in signer, " + TPMGroup, SignerOf(SignController) + " is in signer, " + TPMGroup,
		h.signKeys() + " is " + SignerOf(SignWeb) + "'s alone (0700)", h.signSockets() + " is root's, entered by " + SignGroupOf(SignWeb) + " alone (0750)"} {
		h.says(out, "ok      "+line)
	}
	if strings.Contains(out, "severino-hq-sign-probe") {
		t.Errorf("a probe with nothing to say is printed:\n%s", out)
	}

	// Root asks as itself, on a host with no sudo among them.
	h.checker.Root = true
	h.Over(func(c hosttest.Call) (bool, error) {
		if c.Args[0] == "sudo" {
			t.Errorf("root asked through sudo: %s", c.Line)
		}
		if !c.Is("nft ") {
			return false, nil
		}
		c.Line = "sudo -n " + c.Line
		return true, h.answer(c)
	})
	h.check(CheckReady)
}

// Which devices HQ answers is said, with what lets another network in, and
// an HQ that answers none a person has is not well.
func TestTheNetworksLetInAreSaid(t *testing.T) {
	const letsIn = "'sudo hq-host install --network NETWORK' lets"
	for name, c := range map[string]struct {
		settings  string
		onTailnet bool
		want      int
		says      string
	}{
		"the tailnet":         {"", true, CheckReady, "ok      HQ lets in devices on your tailnet"},
		"a network":           {`"settings": {"SEVERINO_TRUSTED_NETWORKS": "10.0.0.0/24"},`, false, CheckReady, "ok      HQ lets in devices on 10.0.0.0/24"},
		"a tailnet not there": {"", false, CheckFailed, "FAIL    HQ lets in your tailnet alone, and this machine is on none"},
	} {
		t.Run(name, func(t *testing.T) {
			h := newCheckHost(t)
			h.checker.OnTailnet = func() bool { return c.onTailnet }
			put(t, h.checker.HostConfig, strings.Replace(hostJSON, "{", "{"+c.settings, 1))

			out := h.check(c.want)

			h.says(out, c.says)
			if !strings.Contains(out, letsIn) {
				t.Errorf("it says no way to let a network in:\n%s", out)
			}
		})
	}
}

// Each thing the check can find is one line in its own words, with the exit
// it comes to: a fault fails, what cannot be read without root is said and
// leaves the verdict to the rest, and a host nothing vouches for has none.
func TestEachThingFoundOnAHostIsSaidAndCounted(t *testing.T) {
	installed := time.Now().Add(-time.Hour).Truncate(time.Second)
	since, earlier := installed.Add(time.Minute), installed.Add(-time.Minute)
	web := SignProbeOf(SignWeb)
	verify := func(out string) func(*checkHost) {
		return func(h *checkHost) { h.verify, h.verifyErr = out, true }
	}
	open := func(path string, mode os.FileMode) func(*checkHost) {
		return func(h *checkHost) { h.open(h.lib(path), mode) }
	}
	// sudoless is a host whose sudo asks for a password, so its drift unit's
	// last run is the evidence, the runner's sudo rules' among it.
	sudoless := func(drift Unit) func(*checkHost) {
		return func(h *checkHost) { h.password, h.drift = true, drift }
	}
	running := ranAt(since, true)
	running.ActiveState = "activating"
	probe := func(run Unit, said string) func(*checkHost) {
		run.StatusText = said
		return func(h *checkHost) { h.probe = run }
	}
	holds := func(shown string) func(*checkHost) { return func(h *checkHost) { h.web = shown } }
	config := func(edit func(string) string) func(*checkHost) {
		return func(h *checkHost) { put(h.t, h.checker.HostConfig, edit(hostJSON)) }
	}
	madeOn := func(machine string) func(*checkHost) {
		return func(h *checkHost) { put(h.t, filepath.Join(h.checker.State, keysMachineName), machine+"\n") }
	}
	boots := func(run Unit) func(*checkHost) {
		return func(h *checkHost) {
			h.booted = run
			put(h.t, firstBootFile(h.checker.HostConfig), "{}")
		}
	}
	inFile := shownAt + ClientKeyEnv + "=" + ClientKeyInFile
	for name, c := range map[string]struct {
		arrange func(*checkHost)
		exit    int
		// says is the line it adds, with <lib>, <keys>, <sockets>, <config> and
		// <workerd> for the host's own paths.
		says string
	}{
		"a full disk":                        {func(h *checkHost) { h.checker.FreeBytes = 1 << 62 }, CheckFailed, "MiB free on /; the deploy needs "},
		"an HQ that does not answer":         {func(h *checkHost) { h.health = "unhealthy" }, CheckFailed, "FAIL    HQ is unhealthy; 'journalctl -u " + hostcore.WebUnit},
		"a renderer that failed":             {func(h *checkHost) { h.renderer.ActiveState = "failed" }, CheckFailed, "FAIL    the renderer failed"},
		"a host that is not its release":     {verify("drift: deploy/bin/hq-host differs from the image's\n"), CheckFailed, "FAIL    deploy/bin/hq-host differs from the image's"},
		"a runner sudo rule verify finds":    {verify("drift: deployer may run any command through sudo\n"), CheckFailed, "FAIL    deployer may run any command through sudo"},
		"a sudo target others can write":     {open("deploy/bin/hq-host", 0o775), CheckFailed, "hq-host is writable by its group or others"},
		"a way to it others can write":       {open("deploy/bin", 0o777), CheckFailed, "bin is writable by its group or others; a sudo rule runs <lib>/deploy/bin/hq-host"},
		"a sudo target that is missing":      {func(h *checkHost) { os.Remove(h.lib("deploy/bin/hq-host")) }, CheckFailed, "hq-host cannot be read"},
		"a sudo target that is a link":       {func(h *checkHost) { h.link("/bin/sh", h.lib("deploy/bin/hq-host")) }, CheckFailed, "hq-host is a symlink"},
		"a sudo target that is not root's":   {func(h *checkHost) { h.checker.RootUID++ }, CheckFailed, "hq-host is not owned by root"},
		"a workerd the install did not make": {func(h *checkHost) { put(h.t, h.checker.Workerd, "another program") }, CheckFailed, "workerd is not the program the install verified"},

		"no drift run":                      {sudoless(Unit{}), CheckUnverified, "UNKNOWN hq-host verify needs a password here"},
		"a drift run since the install":     {sudoless(ranAt(since, true)), CheckReady, "ok      the host is the release it runs, the runner's sudo rules with it (" + DriftUnit},
		"a drift run before the install":    {sudoless(ranAt(earlier, true)), CheckUnverified, "UNKNOWN"},
		"a drift run still going":           {sudoless(running), CheckUnverified, "UNKNOWN"},
		"a drift run that failed":           {sudoless(ranAt(since, false)), CheckFailed, DriftUnit + " failed since this release was installed"},
		"a release with no install to date": {func(h *checkHost) { h.password = true; os.Remove(h.lib(".source")) }, CheckUnverified, "when this release was installed cannot be read"},

		"another egress table": {func(h *checkHost) {
			h.table = strings.Replace(EgressRules(), "\t\tiifname \"hq-renovate0\" drop\n", "", 1)
		}, CheckFailed, "FAIL    the Renovate egress table " + EgressTable + " is not the one hq-host renders"},
		"no egress table yet":                {func(h *checkHost) { h.tables = "table inet host_filter\n" }, CheckReady, "ok      the Renovate egress table is not loaded; each run loads it before it starts"},
		"an egress table root alone can see": {func(h *checkHost) { h.nftDenied = true }, CheckReady, "skip    the Renovate egress table cannot be read without root here"},

		"a probe that says what signs":    {probe(ranAt(since, true), "the TPM signs"), CheckReady, "ok      " + web + ": the TPM signs"},
		"a probe that says what is wrong": {probe(ranAt(since, false), "load the key: run `x`"), CheckFailed, "FAIL    " + web + ": load the key: run `x`"},
		"a probe that failed in silence":  {probe(ranAt(since, false), ""), CheckFailed, "FAIL    " + web + " failed before it could say why; 'journalctl -u " + web + "' there"},
		"a probe from before the install": {probe(ranAt(earlier, true), ""), CheckFailed, web + " has not run since this release was installed; run 'sudo systemctl start " + web + "'"},
		"a probe never run since boot":    {probe(Unit{ActiveState: "inactive", Result: "success"}, ""), CheckFailed, web + " has not run since this release was installed"},
		"a host without the probe":        {func(h *checkHost) { h.probe = Unit{LoadState: "not-found"} }, CheckFailed, web + " has not run since this release was installed"},

		"a signer outside the TPM's group": {func(h *checkHost) { h.groups = []string{"signer"} }, CheckFailed,
			"FAIL    " + SignerOf(SignWeb) + " is in signer and not " + TPMGroup + ", so it cannot open " + TPMDevice + "; 'sudo " + HostProgram + " install' makes it"},
		"no signer account":                {func(h *checkHost) { h.account = errors.New("unknown user") }, CheckFailed, "FAIL    web's signer account " + SignerOf(SignWeb) + " cannot be read (unknown user)"},
		"a key's directory others enter":   {func(h *checkHost) { h.open(h.signKeys(), 0o750) }, CheckFailed, "FAIL    <keys> is drwxr-x---"},
		"a socket's directory that is not": {func(h *checkHost) { os.Remove(h.signSockets()) }, CheckFailed, "FAIL    <sockets> cannot be read"},

		// run-web decides once, as the web starts, what holds its sign-in key,
		// so one that differs from host.json is told its restart.
		"a web on its key's file":           {holds(inFile), CheckFailed, "FAIL    the running web holds its sign-in key as file, and <config> names tpm:"},
		"a web told where to restart":       {holds(inFile), CheckFailed, "'sudo systemctl restart " + hostcore.WebUnit + "' there starts it so"},
		"a web without the signer's socket": {holds(shownAt + ClientKeyEnv + "=" + ClientKeyInTPM + filepath.Join(SignSocketTarget, SignSocketName)), CheckFailed, "without the signer's socket"},
		"a signer no longer named": {config(func(live string) string {
			before, _, _ := strings.Cut(live, ",\n  \"signer\"")
			return before + "\n}\n"
		}), CheckFailed, "names file; 'sudo systemctl restart " + hostcore.WebUnit},
		"a web at another address":       {holds(strings.Replace(inFile, "hq.example.com", "old.example.com", 1)), CheckFailed, "FAIL    the running web is not at https://hq.example.com, which <config> names"},
		"a host that names no address":   {config(func(string) string { return "{}" }), CheckFailed, "FAIL    <config> names no address, so HQ refuses every browser but this host's"},
		"a web that cannot be inspected": {func(h *checkHost) { h.webGone = true }, CheckReady, "skip    the running web cannot be inspected here"},

		"keys made on this machine":    {madeOn("here"), CheckReady, "ok      HQ's keys were made on this machine"},
		"keys copied from another":     {madeOn("elsewhere"), CheckFailed, "FAIL    HQ's keys were copied from another machine"},
		"a first boot that failed":     {boots(Unit{ActiveState: "failed", StatusText: "its disk is full"}), CheckFailed, "is not finished: its disk is full"},
		"a first boot still under way": {boots(Unit{ActiveState: "active"}), CheckUnverified, "UNKNOWN HQ is being installed on this copy"},

		// Every reader of host.json is this release's.
		"a host.json of a later release": {config(func(live string) string {
			return strings.Replace(live, "{", `{"a_later_release": {},`, 1)
		}), CheckFailed, "a_later_release"},
	} {
		t.Run(name, func(t *testing.T) {
			h := newCheckHost(t)
			if err := os.Chtimes(h.lib(".source"), installed, installed); err != nil {
				t.Fatal(err)
			}
			says := strings.NewReplacer("<lib>", h.checker.Lib, "<keys>", h.signKeys(), "<sockets>", h.signSockets(), "<config>", h.checker.HostConfig).Replace(c.says)
			c.arrange(h)

			out := h.check(c.exit)

			h.says(out, says)
			// The rules are said to differ, never printed.
			if strings.Contains(out, "iifname") {
				t.Errorf("the check printed the table:\n%s", out)
			}
		})
	}
}
