package host

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// containers is every container hq-host makes, by what it is for, as the
// arguments docker is given: each launcher run on a host that has everything
// it could lend.
func containers(t *testing.T) map[string][]string {
	t.Helper()
	found := map[string][]string{}
	for _, pass := range []Pass{Plan, Apply, Glance, Listen} {
		l := newLaunch(t)
		glanceDocument(t, l)
		write := func(path string) {
			if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, []byte("example\n"), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		l.controller.LocalEvents, l.controller.LocalKeys = filepath.Join(l.f.root, "local", "listener.sock"), filepath.Join(l.f.root, "keys")
		for _, path := range []string{l.controller.UnitSocket, l.controller.LocalEvents, filepath.Join(l.controller.LocalKeys, LocalEventsTokenName),
			filepath.Join(l.controller.CertStore, "example.crt"), filepath.Join(l.controller.Backups, "severino-hq-20291231T031500Z.tar.gz.age")} {
			write(path)
		}
		l.controller.LookPath = func(string) (string, error) { return "/usr/bin/op", nil }
		l.run(t, pass)
		found["controller "+pass.String()] = l.args
	}

	found["automation worker"] = newWorker(t).run(t)[0]

	v := newRenovation(t)
	v.spool(t, exampleRun("example"))
	if err := v.r.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	found["renovate"] = v.calls[slices.IndexFunc(v.calls, runsContainer)][1:]

	live := Web{Image: next, SealPublic: SealPublicKey, TailscaleRun: TailscaleRunDir, ClientKey: ClientKeyOf(Config{}, SignWebDir)}
	found["web"], found["release phase"] = live.Args(), live.ReleaseArgs()

	// A deploy makes the rest: the rehearsal's, the setup's, and the ones
	// files are copied out of.
	f := newFakeHost(t)
	if err := f.machine.Record(running); err != nil {
		t.Fatal(err)
	}
	d, _ := newDeployer(f)
	f.rehearses(&rehearsal{})
	program := f.machine.Command
	f.machine.Command = func(ctx context.Context, name string, args ...string) *exec.Cmd {
		if name == "docker" && (args[0] == "run" || args[0] == "create") {
			found[deployed(t, args)] = args
		}
		return program(ctx, name, args...)
	}
	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}
	if _, err := f.machine.SetupDrift(context.Background(), f.machine.Lib); err != nil {
		t.Fatal(err)
	}
	return found
}

// deployed is what a container a deploy makes is for.
func deployed(t *testing.T, args []string) string {
	t.Helper()
	name := ""
	if i := slices.Index(args, "--name"); i >= 0 {
		name = args[i+1]
	}
	switch {
	case args[0] == "create":
		return "opened image"
	case name == rehearsalName:
		return "rehearsal web"
	case name == rehearsalName+ReleaseSuffix:
		return "rehearsal release phase"
	case name == rehearsalPlan:
		return "rehearsal plan"
	case name == rehearsalCopy && slices.Contains(args, "ionice"):
		return "rehearsal copy"
	case name == rehearsalCopy:
		return "rehearsal copy's owner"
	case strings.HasPrefix(name, "severino-hq-setup-") && slices.Contains(args, "--check"):
		return "setup check"
	case strings.HasPrefix(name, "severino-hq-setup-"):
		return "setup"
	}
	t.Fatalf("a deploy makes a container nothing here names: %v", args)
	return ""
}

// Each container hq-host makes is the confined one but for what is written
// here: its limits, the network it joins, what it writes that outlives it,
// and each protection it goes without.
func TestEachContainerIsConfinedButForWhatItIsGiven(t *testing.T) {
	web := []string{"1g, 512 processes", "runs as the image's user",
		"writes /data", "writes /exports", "writes /media", "writes /run/hq-automation-bridge", "writes /run/hq-bridge", "writes /run/hq-events-bridge",
		"writes /run/severino-hq", "writes /spool"}
	pass := []string{"256m, 128 processes", "joins host", "writes /run/severino-hq-unit", "writes /run/severino-hq/out", "writes /var/lib/severino-hq/acme"}
	want := map[string][]string{
		"controller plan":         pass,
		"controller apply":        pass,
		"controller glance":       {"256m, 128 processes", "joins host"},
		"controller listen":       {"128m, 64 processes", "joins severino-hq-listener", "writes the events Worker's socket"},
		"rehearsal plan":          {"256m, 128 processes", "joins host", "writes /var/lib/severino-hq/acme"},
		"automation worker":       {"512m, 512 processes", "joins severino-hq-automation", "writes /var/lib/hq-automation"},
		"renovate":                {"4g, 512 processes", "joins severino-hq-renovate", "runs what it writes to /tmp", "runs as 12021", "writes /home/ubuntu", "writes /opt/containerbase", "writes /run/renovate/report", "writes /runner/cache"},
		"web":                     append([]string{"fetches its image", "joins host"}, web...),
		"release phase":           append([]string{"fetches its image"}, web...),
		"rehearsal web":           web,
		"rehearsal release phase": web,
		"rehearsal copy":          {"512m, 512 processes", "writes /data", "writes /src"},
		"rehearsal copy's owner":  {"512m, 512 processes", "holds CHOWN", "holds DAC_OVERRIDE", "runs as 0:0", "writes /data"},
		"opened image":            {"512m, 512 processes"},
		"setup":                   {"1g, 512 processes", "is root on the host", "runs as 0"},
		"setup check":             {"1g, 512 processes", "runs as 0"},
	}

	found := containers(t)

	for name, args := range found {
		got, expected := granted(args), slices.Sorted(slices.Values(want[name]))
		if !slices.Equal(got, expected) {
			t.Errorf("%s: %q, want %q\n%q", name, got, expected, args)
		}
	}
	for name := range want {
		if found[name] == nil {
			t.Errorf("nothing makes %s", name)
		}
	}
}

// granted is what docker's args give a container beyond the confined one.
func granted(args []string) []string {
	has := func(words ...string) bool {
		return strings.Contains(strings.Join(args, "\n")+"\n", "\n"+strings.Join(words, "\n")+"\n")
	}
	value := func(flag string) string {
		if i := slices.Index(args, flag); i >= 0 {
			return args[i+1]
		}
		return ""
	}
	given := []string{value("--memory") + ", " + value("--pids-limit") + " processes"}
	add := func(when bool, what string) {
		if when {
			given = append(given, what)
		}
	}
	add(has("--privileged") && has("--pid", "host"), "is root on the host")
	add(!has("--privileged") && (!has("--cap-drop", "ALL") || !has("--security-opt", "no-new-privileges:true")), "may gain privilege")
	add(!has("--read-only"), "writes its root")
	add(!has("--pull", "never"), "fetches its image")
	add(!has("--network", "none"), "joins "+value("--network"))
	add(value("--user") == "", "runs as the image's user")
	add(!slices.Contains([]string{"", fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID)}, value("--user")), "runs as "+value("--user"))
	add(!strings.HasSuffix(value("--tmpfs"), ",noexec,nosuid,nodev") && value("--tmpfs") != "/tmp:noexec,nosuid,nodev", "runs what it writes to /tmp")
	for i, arg := range args {
		add(arg == "--cap-add", "holds "+args[min(i+1, len(args)-1)])
		add(strings.Contains(arg, "docker.sock"), "reaches docker")
		if arg != "--mount" || strings.HasSuffix(args[i+1], ",readonly") {
			continue
		}
		source, target, _ := strings.Cut(args[i+1], "target=")
		if strings.Contains(source, "source="+target+",") && strings.HasSuffix(target, "/local") {
			target = "the events Worker's socket"
		}
		add(true, "writes "+target)
	}
	slices.Sort(given)
	return given
}

func TestAContainerWithoutLimitsIsNotMade(t *testing.T) {
	for _, short := range []limits{{}, {memory: "512m"}, {processes: 512}} {
		func() {
			defer func() {
				if recover() == nil {
					t.Errorf("a container is made with %+v", short)
				}
			}()
			container{image: next, limits: short}.arguments()
		}()
	}
}
