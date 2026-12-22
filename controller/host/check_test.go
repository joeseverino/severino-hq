package host

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// checkHost is a deploy host as the previous release left it, answering a
// check the way systemd and sudo would.
type checkHost struct {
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
	free    uint64
	// tables and table are what root's nft lists; nftDenied makes sudo ask
	// for a password instead.
	tables, table string
	nftDenied     bool
	// web is what docker inspect shows of the running web's key holder, as
	// webKeyShown prints it; webGone fails the inspect.
	web     string
	webGone bool
	// workerd is what the installed workerd says its version is.
	workerd string
}

func newCheckHost(t *testing.T) *checkHost {
	t.Helper()
	root := t.TempDir()
	h := &checkHost{t: t, verify: "The host is its release.", free: 1 << 40, probe: ranAt(time.Now().Add(time.Minute), true),
		groups: []string{"signer", TPMGroup},
		tables: "table inet host_filter\ntable ip filter\ntable inet " + EgressTable + "\n",
		// nft lists with a tab per level and wraps a long set.
		table:   strings.Replace(EgressRules(), "100.64.0.0/10, ", "100.64.0.0/10,\n\t\t\t\t     ", 1),
		web:     ClientKeyEnv + "=" + ClientKeyInTPM + filepath.Join(SignSocketTarget, SignSocketName) + " mounted",
		workerd: WorkerdReports}
	lib := filepath.Join(root, "lib")
	config := filepath.Join(root, "host.json")
	if err := os.WriteFile(config, []byte(hostJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	h.checker = &Checker{
		Lib: lib, RootUID: uint32(os.Getuid()),
		FreeBytes: DeployFreeBytes, Free: func(string) (uint64, error) { return h.free, nil },
		Command: h.command, Units: h, Out: &h.out,
		SignKeys: filepath.Join(root, "keys"), SignSockets: filepath.Join(root, "sockets"),
		Account:    func(string) (uint32, []string, error) { return uint32(os.Getuid()), h.groups, h.account },
		GroupID:    func(string) (uint32, error) { return uint32(os.Getgid()), nil },
		HostConfig: config, Workerd: filepath.Join(root, "workerd", "workerd"),
	}
	h.installWorkerd([]byte("the pinned workerd"))
	for _, caller := range SignCallers {
		h.dir(filepath.Join(root, "keys", caller), 0o700)
		h.dir(filepath.Join(root, "sockets", caller), 0o750)
	}
	for _, path := range []string{"deploy/bin/hq-host", "deploy/bin/hq-edge", ".source"} {
		h.file(filepath.Join(lib, path), 0o755)
	}
	return h
}

// installWorkerd puts program where the install would, with the record it
// writes beside it.
func (h *checkHost) installWorkerd(program []byte) {
	h.t.Helper()
	h.file(h.checker.Workerd, 0o755)
	if err := os.WriteFile(h.checker.Workerd, program, 0o755); err != nil {
		h.t.Fatal(err)
	}
	sum := sha256.Sum256(program)
	record, _ := json.Marshal(WorkerdInstalled{Integrity: WorkerdIntegrity, SHA256: hex.EncodeToString(sum[:])})
	if err := os.WriteFile(h.checker.Workerd+".release", record, 0o644); err != nil {
		h.t.Fatal(err)
	}
}

func (h *checkHost) file(path string, mode os.FileMode) {
	h.t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		h.t.Fatal(err)
	}
	if err := os.WriteFile(path, nil, mode); err != nil {
		h.t.Fatal(err)
	}
	if err := os.Chmod(path, mode); err != nil {
		h.t.Fatal(err)
	}
}

func (h *checkHost) dir(path string, mode os.FileMode) {
	h.t.Helper()
	if err := os.MkdirAll(path, mode); err != nil {
		h.t.Fatal(err)
	}
	if err := os.Chmod(path, mode); err != nil {
		h.t.Fatal(err)
	}
}

func (h *checkHost) Unit(_ context.Context, name string) (Unit, error) {
	return map[string]Unit{DriftUnit: h.drift, SignProbeOf(SignWeb): h.probe, SignProbeOf(SignController): h.probe}[name], nil
}

func (h *checkHost) Loaded(context.Context, string) ([]string, error) { return nil, nil }

func (h *checkHost) command(ctx context.Context, name string, args ...string) *exec.Cmd {
	call := strings.Join(append([]string{name}, args...), " ")
	answer := func(out string, code int) *exec.Cmd {
		return exec.CommandContext(ctx, "/bin/sh", "-c", `printf '%s' "$1"; exit "$2"`, "sh", out, strconv.Itoa(code))
	}
	switch {
	case name == "sudo" && args[0] != "-n":
		h.t.Errorf("a sudo that could prompt: %s", call)
	case name == h.checker.Workerd:
		return answer(h.workerd+"\n", 0)
	case strings.HasPrefix(call, "docker inspect --format "):
		if h.webGone {
			return answer("Error: No such object: severino-hq\n", 1)
		}
		return answer(h.web+"\n", 0)
	case strings.HasPrefix(call, "sudo -n nft list") && h.nftDenied:
		return answer("sudo: a password is required\n", 1)
	case call == "sudo -n nft list tables":
		return answer(h.tables, 0)
	case call == "sudo -n nft list table inet "+EgressTable:
		return answer(h.table, 0)
	case strings.HasSuffix(call, "/deploy/bin/hq-host verify"):
		switch {
		case h.password:
			return answer("sudo: a password is required\n", 1)
		case h.verifyErr:
			return answer(h.verify, 1)
		}
		return answer(h.verify, 0)
	}
	h.t.Errorf("ran %s", call)
	return answer("", 127)
}

func (h *checkHost) check(want int) string {
	h.t.Helper()
	h.out.Reset()
	h.checker.failed, h.checker.unverified = false, false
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

func TestACurrentHostIsReady(t *testing.T) {
	h := newCheckHost(t)

	out := h.check(CheckReady)

	h.says(out, "ok      the host is the release it runs, the runner's sudo rules with it")
	h.says(out, filepath.Join(h.checker.Lib, "deploy", "bin", "hq-host")+" is root's alone")
	h.says(out, filepath.Join(h.checker.Lib, "deploy", "bin", "hq-edge")+" is root's alone")
	h.says(out, "ok      "+h.checker.Workerd+" is workerd "+WorkerdVersion)
}

func TestEachHostFaultFailsAndSaysWhatItIs(t *testing.T) {
	for name, c := range map[string]struct {
		arrange func(*checkHost)
		says    string
	}{
		"a full disk": {func(h *checkHost) { h.free = 1 << 20 }, "the deploy needs 512 MiB"},
		"a host that is not its release": {func(h *checkHost) {
			h.verify, h.verifyErr = "drift: deploy/bin/hq-host differs from the image's\n", true
		}, "FAIL    deploy/bin/hq-host differs from the image's"},
		"a runner sudo rule verify finds": {func(h *checkHost) {
			h.verify, h.verifyErr = "drift: deployer may run any command through sudo\n", true
		}, "FAIL    deployer may run any command through sudo"},
		"a sudo target others can write": {func(h *checkHost) {
			if err := os.Chmod(filepath.Join(h.checker.Lib, "deploy", "bin", "hq-host"), 0o775); err != nil {
				h.t.Fatal(err)
			}
		}, "hq-host is writable by its group or others"},
		"a directory above a sudo target others can write": {func(h *checkHost) {
			if err := os.Chmod(filepath.Join(h.checker.Lib, "deploy", "bin"), 0o777); err != nil {
				h.t.Fatal(err)
			}
		}, "bin is writable by its group or others; a sudo rule runs " + "<lib>/deploy/bin/hq-host"},
		"a sudo target that is a link": {func(h *checkHost) {
			path := filepath.Join(h.checker.Lib, "deploy", "bin", "hq-host")
			os.Remove(path)
			if err := os.Symlink("/bin/sh", path); err != nil {
				h.t.Fatal(err)
			}
		}, "hq-host is a symlink"},
		"a sudo target that is missing": {func(h *checkHost) {
			os.Remove(filepath.Join(h.checker.Lib, "deploy", "bin", "hq-host"))
		}, "hq-host cannot be read"},
		"no edge receiver to install": {func(h *checkHost) {
			os.Remove(filepath.Join(h.checker.Lib, "deploy", "bin", "hq-edge"))
		}, "hq-edge cannot be read; an edge installs <lib>/deploy/bin/hq-edge as its root receiver"},
		"an edge receiver others can write": {func(h *checkHost) {
			if err := os.Chmod(filepath.Join(h.checker.Lib, "deploy", "bin", "hq-edge"), 0o757); err != nil {
				h.t.Fatal(err)
			}
		}, "hq-edge is writable by its group or others"},
		"a workerd the install did not verify": {func(h *checkHost) {
			if err := os.WriteFile(h.checker.Workerd, []byte("another program"), 0o755); err != nil {
				h.t.Fatal(err)
			}
		}, "workerd is not the program the install verified"},
	} {
		t.Run(name, func(t *testing.T) {
			h := newCheckHost(t)
			c.arrange(h)

			h.says(h.check(CheckFailed), strings.ReplaceAll(c.says, "<lib>", h.checker.Lib))
		})
	}
}

// The egress table is checked where root's nft can be read: the rendered one
// passes, another fails, an absent one waits for the next run, and an
// unreadable one is said and leaves the verdict to the rest.
func TestTheRenovateEgressTableIsTheRenderedOne(t *testing.T) {
	h := newCheckHost(t)
	h.says(h.check(CheckReady), "ok      the Renovate egress table is the one hq-host renders")

	h.table = strings.Replace(EgressRules(), "\t\tiifname \"hq-renovate0\" drop\n", "", 1)
	h.says(h.check(CheckFailed), "FAIL    the Renovate egress table "+EgressTable+" is not the one hq-host renders")

	h.tables = "table inet host_filter\n"
	h.says(h.check(CheckReady), "ok      the Renovate egress table is not loaded; each run loads it before it starts")

	h.nftDenied = true
	out := h.check(CheckReady)
	h.says(out, "skip    the Renovate egress table cannot be read without root here")
	if strings.Contains(out, "drop") {
		t.Error("the check printed the table")
	}
}

// Where sudo needs a password, the drift unit's run since the release was
// installed is the evidence, for the runner's sudo rules as for the tree, and
// the check lists no account's rules itself (the fake refuses any other
// call); without such a run there is no verdict on the host.
func TestWithoutSudoTheDriftUnitIsTheEvidence(t *testing.T) {
	h := newCheckHost(t)
	h.password = true
	installed := time.Now().Add(-time.Hour).Truncate(time.Second)
	if err := os.Chtimes(filepath.Join(h.checker.Lib, ".source"), installed, installed); err != nil {
		t.Fatal(err)
	}

	h.says(h.check(CheckUnverified), "UNKNOWN hq-host verify needs a password here")

	h.drift = ranAt(installed.Add(time.Minute), true)
	h.says(h.check(CheckReady), "ok      the host is the release it runs, the runner's sudo rules with it ("+DriftUnit)

	h.drift = ranAt(installed.Add(-time.Minute), true)
	h.check(CheckUnverified)

	h.drift = ranAt(installed.Add(time.Minute), false)
	h.says(h.check(CheckFailed), DriftUnit+" failed since this release was installed")

	h.drift = ranAt(installed.Add(time.Minute), true)
	h.drift.ActiveState = "activating"
	h.check(CheckUnverified)

	h.drift = ranAt(installed.Add(time.Minute), true)
	os.Remove(filepath.Join(h.checker.Lib, ".source"))
	h.says(h.check(CheckUnverified), "when this release was installed cannot be read")
}

// Each caller's signer is its account in the TPM's group, its key's
// directory its alone and its socket's root's behind its group, each said in
// a line; its probe since the install says what holds its key, or fails with
// why and the command that fixes it. A probe with nothing to say says
// nothing, and a release that predates the probe is told it comes with this
// one.
func TestEachSignerAndWhatItsProbeSaidAreTheCheck(t *testing.T) {
	h := newCheckHost(t)
	installed := time.Now().Add(-time.Hour).Truncate(time.Second)
	if err := os.Chtimes(filepath.Join(h.checker.Lib, ".source"), installed, installed); err != nil {
		t.Fatal(err)
	}
	out := h.check(CheckReady)
	for _, caller := range SignCallers {
		h.says(out, "ok      "+SignerOf(caller)+" is in signer, "+TPMGroup)
		h.says(out, "ok      "+filepath.Join(h.checker.SignKeys, caller)+" is "+SignerOf(caller)+"'s alone (0700)")
		h.says(out, "ok      "+filepath.Join(h.checker.SignSockets, caller)+" is root's, entered by "+SignGroupOf(caller)+" alone (0750)")
	}
	if strings.Contains(out, "severino-hq-sign-probe") {
		t.Errorf("a probe with nothing to say is printed:\n%s", out)
	}

	h.probe = ranAt(installed.Add(time.Minute), true)
	h.probe.StatusText = "the TPM signs and loads HQ's web key"
	h.says(h.check(CheckReady), "ok      "+SignProbeOf(SignWeb)+": the TPM signs and loads HQ's web key")

	h.probe = ranAt(installed.Add(time.Minute), false)
	h.probe.StatusText = "load the key: not provisioned: run `x`"
	h.says(h.check(CheckFailed), "FAIL    "+SignProbeOf(SignController)+": load the key: not provisioned: run `x`")
	h.probe = ranAt(installed.Add(time.Minute), false)
	h.says(h.check(CheckFailed), "FAIL    "+SignProbeOf(SignWeb)+" failed before it could say why; 'journalctl -u "+SignProbeOf(SignWeb)+"' there")

	for name, run := range map[string]Unit{
		"before this release": ranAt(installed.Add(-time.Minute), true),
		"never since boot":    {ActiveState: "inactive", Result: "success"},
	} {
		h.probe = run
		if out := h.check(CheckFailed); !strings.Contains(out, SignProbeOf(SignWeb)+" has not run since this release was installed; run 'sudo systemctl start "+SignProbeOf(SignWeb)+"'") {
			t.Errorf("a probe run %s is told:\n%s", name, out)
		}
	}
	h.probe = ranAt(installed.Add(time.Minute), true)

	h.groups = []string{"signer"}
	h.says(h.check(CheckFailed), "FAIL    "+SignerOf(SignWeb)+" is in signer and not "+TPMGroup+", so it cannot open "+TPMDevice+"; 'sudo "+HostProgram+" install' makes it")
	h.groups = []string{"signer", TPMGroup}
	h.account = errors.New("unknown user")
	h.says(h.check(CheckFailed), "FAIL    web's signer account "+SignerOf(SignWeb)+" cannot be read (unknown user)")
	h.account = nil

	h.dir(filepath.Join(h.checker.SignKeys, SignWeb), 0o750)
	h.says(h.check(CheckFailed), "FAIL    "+filepath.Join(h.checker.SignKeys, SignWeb)+" is drwxr-x---")
	h.dir(filepath.Join(h.checker.SignKeys, SignWeb), 0o700)
	// A directory above the keys that shuts the signer's account out, as
	// that account would meet it, whoever runs the check.
	t.Cleanup(func() { _ = os.Chmod(h.checker.SignKeys, 0o755) })
	h.dir(h.checker.SignKeys, 0o070)
	h.says(h.check(CheckFailed), "FAIL    "+SignerOf(SignWeb)+" cannot enter "+h.checker.SignKeys+" (")
	h.dir(h.checker.SignKeys, 0o755)
	if err := os.Remove(filepath.Join(h.checker.SignSockets, SignController)); err != nil {
		t.Fatal(err)
	}
	h.says(h.check(CheckFailed), "FAIL    "+filepath.Join(h.checker.SignSockets, SignController)+" cannot be read")
	h.dir(filepath.Join(h.checker.SignSockets, SignController), 0o750)

	h.probe = Unit{LoadState: "not-found"}
	out = h.check(CheckReady)
	h.says(out, "skip    "+SignProbeOf(SignWeb)+" is not installed yet")
	if strings.Contains(out, SignerOf(SignWeb)) {
		t.Errorf("a release before the signer's accounts checks them:\n%s", out)
	}
}

// The running web holds its sign-in key as host.json names it now, or the
// check fails with the restart that starts it so: run-web decides it once,
// at the start, so a signer named after it is otherwise never taken up. A web
// that cannot be inspected leaves the verdict to the rest.
func TestTheRunningWebHoldsItsKeyAsHostJSONNamesNow(t *testing.T) {
	h := newCheckHost(t)
	restart := "'sudo systemctl restart " + hostcore.WebUnit + "' there starts it so"

	h.check(CheckReady)

	h.web = ClientKeyEnv + "=" + ClientKeyInFile
	out := h.check(CheckFailed)
	h.says(out, "FAIL    the running web holds its sign-in key as file, and "+h.checker.HostConfig+" names tpm:")
	h.says(out, restart)

	h.web = ClientKeyEnv + "=" + ClientKeyInTPM + filepath.Join(SignSocketTarget, SignSocketName)
	h.says(h.check(CheckFailed), "without the signer's socket")

	withoutSigner, _, _ := strings.Cut(hostJSON, ",\n  \"signer\"")
	if err := os.WriteFile(h.checker.HostConfig, []byte(withoutSigner+"\n}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	h.says(h.check(CheckFailed), restart)
	h.web = ClientKeyEnv + "=" + ClientKeyInFile
	h.check(CheckReady)

	h.webGone = true
	h.says(h.check(CheckReady), "skip    the running web cannot be inspected here")
}

// A host.json this release does not read fails the check: each sign-in's
// signer, a controller pass and the web's next start read it through this
// release, and fail on it.
func TestAHostJSONThisReleaseDoesNotReadFailsTheCheck(t *testing.T) {
	h := newCheckHost(t)
	later := strings.Replace(hostJSON, "{", `{"a_later_release": {},`, 1)
	if err := os.WriteFile(h.checker.HostConfig, []byte(later), 0o600); err != nil {
		t.Fatal(err)
	}
	h.says(h.check(CheckFailed), "a_later_release")
}
