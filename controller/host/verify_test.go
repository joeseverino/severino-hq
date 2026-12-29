package host

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// synced is a host whose tree and units are exactly the image's.
func synced(t *testing.T) *fakeHost {
	t.Helper()
	f := newFakeHost(t)
	f.running = running
	if err := f.machine.Sync(context.Background(), next); err != nil {
		t.Fatal(err)
	}
	return f
}

func (f *fakeHost) verify(t *testing.T) []string {
	t.Helper()
	drift, err := f.machine.Verify(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	return drift
}

// Each way a host differs from its release, in its tree or in what the
// runner may run as root, is a drift that names it; a host as its release
// left it, the runner's one rendered rule with it, has none. No drift prints
// the rules.
func TestEachDriftIsNamed(t *testing.T) {
	rules := func(rules string) func(*fakeHost, string) {
		return func(f *fakeHost, program string) {
			f.sudoRules = fmt.Sprintf(sudoListing, f.runnerUser, "    "+strings.ReplaceAll(rules, "<program>", program)+"\n")
		}
	}
	also := func(rule string) func(*fakeHost, string) {
		return func(f *fakeHost, program string) {
			f.sudoRules += "    (root) NOPASSWD: " + strings.ReplaceAll(rule, "<program>", program) + "\n"
		}
	}
	writes := func(path, body string) func(*fakeHost, string) {
		return func(f *fakeHost, _ string) { put(t, filepath.Join(f.machine.Lib, path), body) }
	}
	for name, c := range map[string]struct {
		arrange func(f *fakeHost, program string)
		says    string
	}{
		"none":                     {func(*fakeHost, string) {}, ""},
		"none with the rule alone": {rules("(root) NOPASSWD: <program> deploy *, <program> rehearse *"), ""},

		"an edited program": {writes("deploy/bin/hq-host", "edited"), "deploy/bin/hq-host differs from the image's"},
		"a planted program": {writes("deploy/bin/planted", ""), "deploy/bin/planted is not the image's"},
		"a missing file": {func(f *fakeHost, _ string) {
			os.Remove(filepath.Join(f.machine.Lib, "hq", "config", "controller.json"))
		}, "hq/config/controller.json is missing from the tree"},
		"a tree from another image": {writes(".source", "image sha256:other\n"), "sha256:other"},

		"unrestricted sudo":                          {rules("(ALL : ALL) ALL"), "deployer may run any command through sudo"},
		"no rule":                                    {rules("(root) NOPASSWD: /usr/bin/true"), "deployer has no NOPASSWD sudo rule for <program> deploy *"},
		"no rule for a rehearsal":                    {rules("(root) NOPASSWD: <program> deploy *"), "deployer has no NOPASSWD sudo rule for <program> rehearse *"},
		"a rule that asks a password":                {rules("(root) <program> deploy *"), "deployer has no NOPASSWD sudo rule"},
		"a rule for another subcommand":              {rules("(root) NOPASSWD: <program> deployed"), "deployer has no NOPASSWD sudo rule"},
		"a command HQ does not render":               {also("/usr/local/lib/example/retired *"), "deployer may run /usr/local/lib/example/retired * through sudo, which HQ does not render"},
		"a runner granted the setup":                 {also("<program> setup *"), "deployer may run <program> setup * through sudo, which HQ does not render"},
		"a rule that keeps its caller's environment": {rules("(root) SETENV: NOPASSWD: <program> deploy *, <program> rehearse *"), "deployer may set its own environment through sudo"},
		"a widened rule":                             {also("<program> *"), "deployer may run <program> * through sudo, which HQ does not render"},
		"a listing without commands":                 {func(f *fakeHost, _ string) { f.sudoRules = "User deployer is not allowed to run sudo on example.\n" }, "has no list of commands"},
		"rules that cannot be listed":                {func(f *fakeHost, _ string) { f.fail, f.failSays = []string{"sudo -n -l"}, "sudo-rs: the flag is set\n" }, "could not list deployer's sudo rules: sudo-rs: the flag is set"},
		"a runner that runs as root":                 {func(f *fakeHost, _ string) { f.runnerUser = "root" }, "the Actions runner runs as 'root'"},
		"a runner of another account":                {func(f *fakeHost, _ string) { f.runnerUser = "other" }, "the Actions runner runs as 'other'; it must run as the deploy account, 'deployer'"},
		"two runners":                                {func(f *fakeHost, _ string) { f.runners = append(f.runners, "actions.runner.other.service") }, "expected one Actions runner unit"},
		"no runner":                                  {func(f *fakeHost, _ string) { f.runners = nil }, "expected one Actions runner unit, found: none"},
	} {
		t.Run(name, func(t *testing.T) {
			f := synced(t)
			program := filepath.Join(f.machine.Lib, "deploy", "bin", "hq-host")
			c.arrange(f, program)

			drift := strings.Join(f.verify(t), "\n")

			if want := strings.ReplaceAll(c.says, "<program>", program); !strings.Contains(drift, want) || (want == "") != (drift == "") {
				t.Errorf("not reported: %q\n%s", want, drift)
			}
			if strings.Contains(drift, "secret-marker-example") {
				t.Error("verify printed the sudo rules")
			}
		})
	}
}

func TestAHostWhereHQIsNotRunningCannotBeVerified(t *testing.T) {
	f := synced(t)
	f.fail = []string{"docker inspect"}

	if _, err := f.machine.Verify(context.Background()); err == nil {
		t.Fatal("verified against no running image")
	}
}
