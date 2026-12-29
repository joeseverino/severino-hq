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
	for _, call := range f.Lines() {
		switch {
		case !isSetup(call):
		case strings.Contains(call, " --check "):
			check = call
		default:
			apply = call
		}
	}
	if apply == "" || check == "" {
		t.Fatalf("no apply and check of the setup:\n%s", strings.Join(f.Lines(), "\n"))
	}
	return apply, check
}

// Each run of the setup is in the verified runner by digest, and host.json
// reaches neither by its command line, where Ansible would render a template
// its value held. What each is given is a row of the containers' table.
func TestTheSetupAppliesOnTheHostAndChecksWithoutIt(t *testing.T) {
	f := synced(t)
	vault := "{{ 7 * 7 }} Vault"
	put(t, f.machine.HostConfig, strings.Replace(hostJSON, "Example Vault", vault, 1))

	if err := f.machine.Setup(context.Background(), runnerImage, f.machine.Lib, SetupLog); err != nil {
		t.Fatal(err)
	}
	if _, err := f.machine.SetupDrift(context.Background(), f.machine.Lib); err != nil {
		t.Fatal(err)
	}

	apply, check := f.setupRuns(t)
	for _, call := range []string{apply, check} {
		if !strings.Contains(call, " "+runnerImage+" ") {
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
		"invalid": func(path string) error { return os.WriteFile(path, []byte(`{"vault": "Example Vault"}`), 0o600) },
	} {
		t.Run(name, func(t *testing.T) {
			f := synced(t)
			if err := change(f.machine.HostConfig); err != nil {
				t.Fatal(err)
			}

			if err := f.machine.Setup(context.Background(), runnerImage, f.machine.Lib, SetupLog); err == nil {
				t.Fatal("set up with no valid host configuration")
			}
			if slices.ContainsFunc(f.Lines(), isSetup) {
				t.Errorf("the setup ran: %q", f.Lines())
			}
		})
	}
}

// An install verifies and pulls the runner its tree pins, and only then sets
// the host up in it.
func TestAnInstallSetsUpInTheVerifiedRunner(t *testing.T) {
	f := synced(t)
	d := newDeployer(f)

	if err := d.Install(context.Background()); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}

	verify := signedBy + runnerImage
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
	d := newDeployer(f)
	live, _ := os.ReadFile(f.machine.HostConfig)
	candidate := filepath.Join(t.TempDir(), "host.json")
	later := strings.Replace(hostJSON, "{", `{"a_later_release": {},`, 1)
	put(t, candidate, later)

	if err := d.Configure(context.Background(), candidate); err == nil || !strings.Contains(err.Error(), "a_later_release") {
		t.Fatalf("a configuration this release cannot read was installed: %v", err)
	}
	if held, _ := os.ReadFile(f.machine.HostConfig); string(held) != string(live) {
		t.Errorf("host.json changed to %s", held)
	}
	if slices.ContainsFunc(f.Lines(), isSetup) {
		t.Errorf("the setup ran: %q", f.Lines())
	}

	read := strings.Replace(hostJSON, "Example Vault", "Another Vault", 1)
	put(t, candidate, read)
	if err := d.Configure(context.Background(), candidate); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}
	if held, _ := os.ReadFile(f.machine.HostConfig); string(held) != read {
		t.Errorf("host.json is %s", held)
	}
	if !slices.ContainsFunc(f.Lines(), isSetup) {
		t.Error("the host was not set up on its configuration")
	}

	// The web is told its settings as it starts, so a change of one restarts it.
	const restarts = "systemctl restart severino-hq-web.service"
	if f.called(restarts) {
		t.Error("another vault restarted the web")
	}
	put(t, candidate, strings.Replace(read, "{", `{"settings": {"SEVERINO_SITE_NAME": "Example HQ"},`, 1))
	if err := d.Configure(context.Background(), candidate); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}
	if !f.called(restarts) {
		t.Error("the web was left running on its former settings")
	}
	if args := f.machine.copied(next, Copy{Name: rehearsalName}).Args(); !slices.Contains(args, "SEVERINO_SITE_NAME=Example HQ") {
		t.Errorf("a web is not told the host's setting: %q", args)
	}
}

// Settings written in place of the ones there, not among them, name no
// network. On a machine with no tailnet that shuts every device out, so they
// are refused with host.json as it was, and what to keep is said.
func TestAConfigurationThatShutsEveryDeviceOutIsRefused(t *testing.T) {
	named := strings.Replace(hostJSON, "{", `{"settings": {"SEVERINO_TRUSTED_NETWORKS": "10.0.0.0/24"},`, 1)
	for name, c := range map[string]struct {
		live, candidate    string
		onTailnet, refused bool
	}{
		"the network dropped":      {named, hostJSON, false, true},
		"the tailnet in its place": {named, hostJSON, true, false},
		"kept":                     {named, named, false, false},
		"none was named before":    {hostJSON, hostJSON, false, false},
	} {
		t.Run(name, func(t *testing.T) {
			f := synced(t)
			put(t, f.machine.HostConfig, c.live)
			f.tell()
			d := newDeployer(f)
			d.OnTailnet = func() bool { return c.onTailnet }
			candidate := filepath.Join(t.TempDir(), "host.json")
			put(t, candidate, c.candidate)

			err := d.Configure(t.Context(), candidate)

			if (err != nil) != c.refused {
				t.Fatalf("%v\n%s", err, f.out.String())
			}
			if c.refused && (!strings.Contains(err.Error(), "10.0.0.0/24") || text(f.machine.HostConfig) != c.live || slices.ContainsFunc(f.Lines(), isSetup)) {
				t.Errorf("%v, after %q", err, f.Lines())
			}
		})
	}
}

// An install waits on each signer's probe and fails with what a failed one
// said, its units kept: the host is installed, and its signer is not right.
func TestAnInstallFailsWithWhatAFailedSignerProbeSaid(t *testing.T) {
	f := synced(t)
	f.fail = []string{"systemctl start severino-hq-sign-probe@web.service"}
	f.failSays, f.failExit = "load the key: example-signer cannot enter /var/lib/example", 1
	d := newDeployer(f)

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
	d := newDeployer(f)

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
	put(t, unit, "the host's\n")
	setup := "docker run --pull never --rm --name severino-hq-setup-"
	f.on = map[string]func(){setup: func() {
		_ = os.WriteFile(unit, []byte("the release's\n"), 0o644)
		_ = os.WriteFile(filepath.Join(f.machine.Systemd, "severino-hq-new.timer"), nil, 0o644)
	}}
	f.fail = []string{setup}
	d := newDeployer(f)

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
		put(t, path, body)
	}
	reads := "LoadCredential=KEY:" + credential + "\n[Unit]\n" + restartTriggers + "=" + triggers + "\n"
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
		put(t, filepath.Join(f.machine.Systemd, name), body)
	}
	f.active = append(f.active, "severino-hq-example.service", "severino-hq-example.socket", "severino-hq-once.service")
	count := func(calls ...string) int {
		return len(slices.DeleteFunc(f.Lines(), func(call string) bool { return !slices.Contains(calls, call) }))
	}
	restarts := func(service string) int {
		return count("systemctl try-restart "+service, "systemctl start "+service)
	}
	change := func(path string) {
		put(t, path, "changed")
	}
	setup := func() {
		if err := f.machine.Setup(context.Background(), runnerImage, f.machine.Lib, SetupLog); err != nil {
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
	before := len(f.Lines())
	senders := filepath.Join(f.machine.Systemd, "severino-hq-example.socket.d", "10-senders.conf")
	put(t, senders, "[Socket]\nListenStream=192.0.2.1:8788\n")
	setup()

	if got := restarts("severino-hq-example.service"); got != 4 {
		t.Errorf("the running service was restarted %d times, not once at first and once for each change", got)
	}
	if got := count("systemctl restart severino-hq-example.socket"); got != 2 {
		t.Errorf("the running socket was restarted %d times, not once at first and once for its drop-in", got)
	}
	last := f.Lines()[before:]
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

// A host needs its address alone: the playbook is given no store and no
// runner to render, and one of HQ's own repository's is found where the host
// has it. No other's is taken for it, since the setup lets it deploy as root.
func TestAHostWithItsAddressAloneIsSetUp(t *testing.T) {
	defer func(source string) { BuildSource = source }(BuildSource)
	BuildSource = "example-owner/severino-hq"
	const ours = "actions.runner.Example-Owner-severino-hq.example-host.service"
	for name, c := range map[string]struct {
		runners []string
		user    string
		given   string
		refused bool
	}{
		"no runner":                    {given: `"runner":null`},
		"HQ's own":                     {runners: []string{ours}, user: "hqrunner", given: `"runner":{"unit":"` + ours + `","user":"hqrunner"}`},
		"another repository's":         {runners: []string{"actions.runner.example-notes.example-host.service"}, user: "other", given: `"runner":null`},
		"HQ's own, which runs as root": {runners: []string{ours}, refused: true},
		"two of HQ's":                  {runners: []string{ours, strings.Replace(ours, "example-host", "example-other", 1)}, user: "hqrunner", refused: true},
	} {
		t.Run(name, func(t *testing.T) {
			f := synced(t)
			put(t, f.machine.HostConfig, `{"address": "https://hq.example.com"}`)
			f.runners, f.runnerUser = c.runners, c.user

			vars, err := f.machine.SetupVariables(t.Context(), f.machine.Lib)

			if (err != nil) != c.refused || !strings.Contains(string(vars), c.given) || err == nil && !strings.Contains(string(vars), `"connect":null`) {
				t.Errorf("%v\n%s", err, vars)
			}
			if len(c.runners) == 0 {
				if drift := f.machine.runnerRules(t.Context()); len(drift) > 0 {
					t.Errorf("a host with no runner drifts by one: %q", drift)
				}
			}
		})
	}
}

// Every setup leaves the host its signing key, made once and never printed,
// whatever key its environment holds. The web and a copy are lent the file,
// and told its path and never its value.
func TestAHostHoldsItsOwnSigningKey(t *testing.T) {
	f := synced(t)
	if err := f.machine.Setup(t.Context(), runnerImage, f.machine.Lib, SetupLog); err != nil {
		t.Fatal(err)
	}
	made := text(f.machine.SecretKey)
	if len(made) < 50 {
		t.Fatalf("the host signs with %q", made)
	}
	if info, err := os.Stat(f.machine.SecretKey); err != nil || info.Mode().Perm() != 0o400 {
		t.Errorf("the key's file is %v, %v", info, err)
	}
	put(t, f.machine.AppEnv, "DJANGO_SECRET_KEY='another'\n")
	if err := f.machine.Setup(t.Context(), runnerImage, f.machine.Lib, SetupLog); err != nil {
		t.Fatal(err)
	}
	if again := text(f.machine.SecretKey); again != made {
		t.Errorf("a second setup replaced the key with %q", again)
	}
	lent := strings.Join(f.machine.copied(next, Copy{Name: "example"}).Args(), " ")
	for _, want := range []string{"DJANGO_SECRET_KEY_FILE=/run/secrets/", "source=" + f.machine.SecretKey, "SEVERINO_ADDRESS=https://hq.example.com"} {
		if !strings.Contains(lent, want) {
			t.Errorf("a web is not given %s: %s", want, lent)
		}
	}
	if strings.Contains(lent+f.out.String()+strings.Join(f.Lines(), " "), made) {
		t.Error("the key's value left its file")
	}
}
