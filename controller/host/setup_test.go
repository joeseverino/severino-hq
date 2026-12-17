package host

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// setupRuns is each run of the setup playbook, the apply's and the check's.
func (f *fakeHost) setupRuns(t *testing.T) (apply, check string) {
	t.Helper()
	for _, call := range f.calls() {
		switch {
		case !isSetup(call):
		case strings.Contains(call, " --check "):
			check = call
		default:
			apply = call
		}
	}
	if apply == "" || check == "" {
		t.Fatalf("no apply and check of the setup:\n%s", strings.Join(f.calls(), "\n"))
	}
	return apply, check
}

// An apply reaches the host as root through nsenter; a check holds no
// capability and no network and is lent only read-only binds. Each runs the
// verified runner by digest, and host.json reaches neither by its command
// line, where Ansible would render a template its value held.
func TestTheSetupAppliesAsRootAndChecksWithNothing(t *testing.T) {
	f := synced(t)
	vault := "{{ 7 * 7 }} Vault"
	if err := os.WriteFile(f.machine.HostConfig, []byte(strings.Replace(hostJSON, "Example Vault", vault, 1)), 0o600); err != nil {
		t.Fatal(err)
	}

	if err := f.machine.Setup(context.Background(), runnerImage, f.machine.Lib); err != nil {
		t.Fatal(err)
	}
	if _, err := f.machine.SetupDrift(context.Background(), f.machine.Lib); err != nil {
		t.Fatal(err)
	}

	apply, check := f.setupRuns(t)
	for _, flag := range []string{"--privileged", "--pid host", "--network none", "--read-only", "--connection community.docker.nsenter"} {
		if !strings.Contains(apply, " "+flag+" ") {
			t.Errorf("the apply ran without %s: %s", flag, apply)
		}
	}
	for _, flag := range []string{"--cap-drop ALL", "no-new-privileges:true", "--network none", "--read-only", "--connection local", "--check"} {
		if !strings.Contains(check, " "+flag+" ") {
			t.Errorf("the check ran without %s: %s", flag, check)
		}
	}
	for _, flag := range []string{"--privileged", "--pid", "--cap-add", "--volume", "docker.sock"} {
		if strings.Contains(check, flag) {
			t.Errorf("the check ran with %s: %s", flag, check)
		}
	}
	words := strings.Fields(check)
	for i, word := range words {
		if word == "--mount" && !strings.HasSuffix(words[i+1], ",readonly") {
			t.Errorf("the check was lent %s to write", words[i+1])
		}
	}
	for _, call := range []string{apply, check} {
		if !strings.Contains(call, " --pull never ") || !strings.Contains(call, " "+runnerImage+" ") {
			t.Errorf("the setup ran something other than the runner it was given: %s", call)
		}
		if strings.Contains(call, "7 * 7") {
			t.Errorf("host.json reached the playbook's command line: %s", call)
		}
		_, vars, _ := strings.Cut(call, "setup_vars=")
		vars, _, _ = strings.Cut(vars, " ")
		if filepath.Dir(filepath.Dir(vars)) != f.machine.Runtime {
			t.Errorf("the setup's variables are not root's own beneath the runtime directory: %s", vars)
		}
		if _, err := os.Stat(filepath.Dir(vars)); err == nil {
			t.Errorf("the setup's variables outlived its run: %s", vars)
		}
	}
}

// A host whose configuration is unreadable or invalid runs no setup.
func TestASetupNeedsAValidHostConfiguration(t *testing.T) {
	for name, change := range map[string]func(path string) error{
		"missing": os.Remove,
		"invalid": func(path string) error { return os.WriteFile(path, []byte(`{"vault": ""}`), 0o600) },
	} {
		t.Run(name, func(t *testing.T) {
			f := synced(t)
			if err := change(f.machine.HostConfig); err != nil {
				t.Fatal(err)
			}

			if err := f.machine.Setup(context.Background(), runnerImage, f.machine.Lib); err == nil {
				t.Fatal("set up with no valid host configuration")
			}
			if slices.ContainsFunc(f.calls(), isSetup) {
				t.Errorf("the setup ran: %q", f.calls())
			}
		})
	}
}

// An install verifies and pulls the runner its tree pins, and only then sets
// the host up in it.
func TestAnInstallSetsUpInTheVerifiedRunner(t *testing.T) {
	f := synced(t)
	d, _ := newDeployer(f)

	if err := d.Install(context.Background()); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	verify := "/verifier/cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp " + source.Signer() + " " + runnerImage
	apply := f.setups()
	if len(apply) != 1 || !strings.Contains(apply[0], " "+runnerImage+" ") {
		t.Fatalf("the install did not set the host up in its runner: %q", apply)
	}
	f.before(t, verify, "docker pull "+runnerImage)
	f.before(t, "docker pull "+runnerImage, apply[0])
	// The playbook starts every unit but what starts a controller pass, which
	// comes last, so the first pass finds the rest up.
	f.before(t, apply[0], "systemctl start severino-hq-ring@controller.path")
}

// A configuration reaches host.json only through a release that reads it, so
// one naming a field only a later release knows leaves the live file, and
// every reader of it, as they were.
func TestAConfigurationIsInstalledOnlyOnceThisReleaseReadsIt(t *testing.T) {
	f := synced(t)
	d, _ := newDeployer(f)
	live, _ := os.ReadFile(f.machine.HostConfig)
	candidate := filepath.Join(t.TempDir(), "host.json")
	later := strings.Replace(hostJSON, "{", `{"a_later_release": {},`, 1)
	if err := os.WriteFile(candidate, []byte(later), 0o600); err != nil {
		t.Fatal(err)
	}

	if err := d.Configure(context.Background(), candidate); err == nil || !strings.Contains(err.Error(), "a_later_release") {
		t.Fatalf("a configuration this release cannot read was installed: %v", err)
	}
	if held, _ := os.ReadFile(f.machine.HostConfig); string(held) != string(live) {
		t.Errorf("host.json changed to %s", held)
	}
	if slices.ContainsFunc(f.calls(), isSetup) {
		t.Errorf("the setup ran: %q", f.calls())
	}

	read := strings.Replace(hostJSON, "Example Vault", "Another Vault", 1)
	if err := os.WriteFile(candidate, []byte(read), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := d.Configure(context.Background(), candidate); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}
	if held, _ := os.ReadFile(f.machine.HostConfig); string(held) != read {
		t.Errorf("host.json is %s", held)
	}
	if !slices.ContainsFunc(f.calls(), isSetup) {
		t.Error("the host was not set up on its configuration")
	}
}

// An install waits on each signer's probe and fails with what a failed one
// said, its units kept: the host is installed, and its signer is not right.
func TestAnInstallFailsWithWhatAFailedSignerProbeSaid(t *testing.T) {
	f := synced(t)
	f.fail = []string{"systemctl start severino-hq-sign-probe@web.service"}
	f.failSays, f.failExit = "load the key: example-signer cannot enter /var/lib/example", 1
	d, _ := newDeployer(f)

	err := d.Install(context.Background())
	if err == nil || !strings.Contains(err.Error(), "severino-hq-sign-probe@web.service") || !strings.Contains(err.Error(), f.failSays) {
		t.Fatalf("an install whose signer probe failed ends with %v", err)
	}
	if strings.Contains(err.Error(), "severino-hq-sign-probe@controller.service") {
		t.Errorf("a probe that passed is told as failed: %v", err)
	}
}

// A host that names a signer and has no key yet installs, and is told to
// provision each: a first install makes what --provision needs, so it comes
// before it.
func TestAFirstInstallBeforeAnyKeyPassesAndNamesTheProvision(t *testing.T) {
	f := synced(t)
	f.fail = []string{"systemctl start severino-hq-sign-probe@"}
	// The probe's exit for a key not yet made (SignProbeUnprovisioned).
	f.failSays, f.failExit = "load the key: not provisioned: run `sudo hq-host sign --provision example`", 4
	d, _ := newDeployer(f)

	if err := d.Install(context.Background()); err != nil {
		t.Fatalf("a first install before any key fails: %v", err)
	}
	for _, unit := range []string{"severino-hq-sign-probe@web.service", "severino-hq-sign-probe@controller.service"} {
		if !strings.Contains(f.out.String(), unit+": "+f.failSays) {
			t.Errorf("the install does not name %s's provisioning:\n%s", unit, f.out.String())
		}
	}
}

// A setup that fails part way puts every unit file back as it was.
func TestAFailedSetupPutsTheUnitsBack(t *testing.T) {
	f := synced(t)
	unit := filepath.Join(f.machine.Systemd, "severino-hq-web.service")
	if err := os.WriteFile(unit, []byte("the host's\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	setup := "docker run --rm --pull never --name severino-hq-setup-"
	f.on = map[string]func(){setup: func() {
		_ = os.WriteFile(unit, []byte("the release's\n"), 0o644)
		_ = os.WriteFile(filepath.Join(f.machine.Systemd, "severino-hq-new.timer"), nil, 0o644)
	}}
	f.fail = []string{setup}
	d, _ := newDeployer(f)

	if err := d.Install(context.Background()); err == nil {
		t.Fatal("a failed setup installed")
	}

	if data, _ := os.ReadFile(unit); string(data) != "the host's\n" {
		t.Errorf("a unit the setup replaced was not put back: %q", data)
	}
	if _, err := os.Stat(filepath.Join(f.machine.Systemd, "severino-hq-new.timer")); err == nil {
		t.Error("a unit the setup added was left")
	}
	if !f.called("systemctl daemon-reload") {
		t.Error("systemd was not told the units were put back")
	}
}

// A setup restarts a running service once what it starts on changes: its
// definition, a credential, or what its X-Restart-Triggers names, whether a
// release, a rollback or a renewal changed it. A running socket whose
// definition changes, a drop-in the playbook writes among it, is restarted
// with its service stopped first and started after, so the service starts on
// every socket it now names. One that runs once, or is not running, is never
// restarted, and nothing unchanged is.
func TestASetupRestartsARunningServiceWhoseStartChanged(t *testing.T) {
	f := synced(t)
	credential, triggers := filepath.Join(f.root, "key.pem"), filepath.Join(f.root, "config")
	for path, body := range map[string]string{credential: "first", filepath.Join(triggers, "worker.capnp"): "first"} {
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	reads := "LoadCredential=KEY:" + credential + "\n" + restartTriggers + "=" + triggers + "\n"
	listens := "[Socket]\nListenStream=/run/example/listener.sock\n"
	units := map[string]string{
		"severino-hq-example.service": "[Service]\nExecStart=/bin/true\n" + reads,
		"severino-hq-example.socket":  listens,
		"severino-hq-idle.service":    "[Service]\nExecStart=/bin/true\n" + reads,
		"severino-hq-idle.socket":     listens,
		"severino-hq-once.service":    "[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n" + reads,
	}
	for name, body := range units {
		f.ship(name, body)
		if err := os.WriteFile(filepath.Join(f.machine.Systemd, name), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	f.active = append(f.active, "severino-hq-example.service", "severino-hq-example.socket", "severino-hq-once.service")
	count := func(calls ...string) int {
		return len(slices.DeleteFunc(f.calls(), func(call string) bool { return !slices.Contains(calls, call) }))
	}
	restarts := func(service string) int {
		return count("systemctl try-restart "+service, "systemctl start "+service)
	}
	change := func(path string) {
		if err := os.WriteFile(path, []byte("changed"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	setup := func() {
		if err := f.machine.Setup(context.Background(), runnerImage, f.machine.Lib); err != nil {
			t.Fatal(err)
		}
	}

	// Running from before any record of what it started on.
	setup()
	setup()
	change(credential)
	setup()
	change(filepath.Join(triggers, "worker.capnp"))
	if err := f.machine.RenewTLS(context.Background(), f.machine.Lib); err != nil {
		t.Fatal(err)
	}
	before := len(f.calls())
	senders := filepath.Join(f.machine.Systemd, "severino-hq-example.socket.d", "10-senders.conf")
	if err := os.MkdirAll(filepath.Dir(senders), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(senders, []byte("[Socket]\nListenStream=192.0.2.1:8788\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	setup()

	if got := restarts("severino-hq-example.service"); got != 4 {
		t.Errorf("the running service was restarted %d times, not once at first and once for each change", got)
	}
	if got := count("systemctl restart severino-hq-example.socket"); got != 2 {
		t.Errorf("the running socket was restarted %d times, not once at first and once for its drop-in", got)
	}
	last := f.calls()[before:]
	stop, restart, start := slices.Index(last, "systemctl stop severino-hq-example.service"),
		slices.Index(last, "systemctl restart severino-hq-example.socket"), slices.Index(last, "systemctl start severino-hq-example.service")
	if stop < 0 || stop > restart || restart > start {
		t.Errorf("a changed socket was not restarted between its service's stop and start:\n%s", strings.Join(last, "\n"))
	}
	for _, unit := range []string{"severino-hq-idle.service", "severino-hq-once.service"} {
		if got := restarts(unit); got != 0 {
			t.Errorf("%s was restarted %d times", unit, got)
		}
	}
	if got := count("systemctl restart severino-hq-idle.socket"); got != 0 {
		t.Errorf("a socket not running was restarted %d times", got)
	}
}
