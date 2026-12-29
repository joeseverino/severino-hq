package host

import (
	"context"
	"fmt"
	"maps"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// containers is every container hq-host makes, by what it is for: each
// launcher run on a host that has everything it could lend.
func containers(t *testing.T) map[string]ran {
	t.Helper()
	found := map[string]ran{}
	for _, pass := range []Pass{Probe, Apply, Glance, Listen} {
		l := newLaunch(t)
		l.controller.ClientKey = ClientKeyOf(Config{}, SignControllerDir)
		l.run(t, pass)
		found["controller "+pass.String()] = l.f.plain(l.box())
	}

	w := newWorker(t)
	for _, box := range w.run(t) {
		found["automation worker of "+box.told()["HQ_AUTOMATION_PROFILE"]] = w.f.plain(box)
	}

	v := newRenovation(t)
	v.spool(t, exampleRun("example"))
	if err := v.r.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	found["renovate"] = v.f.plain(v.f.ran[0])

	f := released(t)
	live := Web{Image: next, Roots: f.machine.Roots, SealPublic: SealPublicKey, TailscaleRun: TailscaleRunDir, ClientKey: ClientKeyOf(Config{}, SignWebDir)}
	found["web"], found["release phase"] = f.plain(ran{args: live.Args()}), f.plain(ran{args: live.ReleaseArgs()})

	// A deploy makes the rest: the rehearsal's, the setup's, and the ones
	// files are copied out of.
	d := newDeployer(f)
	f.Over(func(c hosttest.Call) (bool, error) {
		if c.Is("docker create ") {
			found["opened image"] = f.plain(ran{args: c.Args[1:]})
		}
		return false, nil
	})
	if err := d.Release(context.Background(), next); err != nil {
		t.Fatalf("%v\n%s", err, f.out.String())
	}
	if _, err := f.machine.SetupDrift(context.Background(), f.machine.Lib); err != nil {
		t.Fatal(err)
	}
	for _, box := range f.ran {
		found[deployed(t, box.args)] = f.plain(box)
	}
	return found
}

// deployed is what a container a deploy runs is for.
func deployed(t *testing.T, args []string) string {
	t.Helper()
	name := value(args, "--name")
	switch {
	case name == rehearsalName:
		return "rehearsal web"
	case name == rehearsalName+ReleaseSuffix:
		return "rehearsal release phase"
	case name == rehearsalProbe:
		return "rehearsal probe"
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

// afresh is a directory a run makes under a name of its own.
var afresh = regexp.MustCompile(`\b(run|automation|dependency|stage|rehearsal|severino-hq-setup)(?:-listener)?\.[0-9A-Za-z]+`)

// plain is box with each path as a host has it, and none made for one run.
func (f *fakeHost) plain(box ran) ran {
	args := slices.Clone(box.args)
	for i, arg := range args {
		args[i] = afresh.ReplaceAllString(strings.ReplaceAll(arg, f.root, ""), "$1")
	}
	return ran{args: args, files: box.files}
}

// Each container hq-host makes is the confined one but for what is written
// here: its limits, the network it joins, what it reads and writes of the
// host's, and each protection it goes without.
func TestEachContainerIsConfinedButForWhatItIsGiven(t *testing.T) {
	with := func(shared []string, more ...string) []string { return append(slices.Clone(shared), more...) }
	// Each that may reach what this host does is lent the roots it trusts.
	const roots = "reads /run/secrets/roots.pem of /roots.pem"
	web := []string{"signs with a key in file", "1g, 512 processes", "runs as the image's user", "holds in memory /run/hq-web:uid=10001,gid=10001,mode=0700", "writes /spool",
		"reads /run/secrets/severino_hq_env of /run/severino-hq-secrets/web/severino_hq_env"}
	live := with(web, "writes /data of severino-hq_severino_data", "writes /media of severino-hq_severino_media", "writes /exports of severino-hq_severino_exports",
		"writes /run/hq-bridge of severino-hq_severino_bridge", "writes /run/hq-automation-bridge of severino-hq_severino_automation_bridge",
		"writes /run/hq-events-bridge of severino-hq_severino_events_bridge", "writes /run/severino-hq",
		"reads /run/secrets/seal_public_key of /var/lib/severino-hq/seal/public.key", "reads /var/run/tailscale")
	copied := with(web, "writes /data of severino-hq-rehearsal-data", "writes /media", "writes /exports", "writes /run/hq-bridge of severino-hq-rehearsal-bridge",
		"writes /run/hq-automation-bridge", "writes /run/hq-events-bridge", "writes /run/severino-hq of /run/severino-hq-rehearsal/bell")
	// A glance and the listener are given less than a controller pass: no
	// certificate state, unit socket, reading of this host, delivery or way
	// to hand root work.
	lent := []string{"reads /run/secrets/controller-connections.json of /secrets/run/connections.json", "reads /run/secrets/controller-ssh of /secrets/run/ssh",
		roots, "reads /run/severino-hq-runs"}
	pass := with(lent, "signs with a key in file", "is found as severino-hq.role=controller", "256m, 128 processes", "joins host", "reads /run/hq-bridge of severino-hq_severino_bridge", "writes /run/severino-hq-unit of /unit",
		"writes /run/severino-hq/out of /secrets/run/out", "writes /var/lib/severino-hq/acme of /kept/acme", "reads /run/severino-hq/held of /secrets/run/held", "reads /usr/bin/op of /op",
		// The newest archive alone, never an older one, a file that is no
		// archive or a link that names one.
		"reads /var/lib/severino-hq/backups/severino-hq-20291231T031500Z.tar.gz.age of /backups/severino-hq-20291231T031500Z.tar.gz.age",
		"reads /var/lib/severino-hq/seal of /kept/seal")
	worker := func(profile string) []string {
		return []string{"is found as severino-hq.role=automation", "512m, 512 processes", "joins severino-hq-automation", "runs python -m hq_runner", "writes /var/lib/hq-automation of /journal",
			"reads /run/hq-automation-bridge of severino-hq_severino_automation_bridge", "reads /run/secrets/automation-connections.json of /secrets/automation/connections.json",
			"reads /run/secrets/automation-ssh of /secrets/automation/profiles/" + profile + "/ssh", "reads /run/secrets/automation-token of /secrets/automation/token"}
	}
	const playbook = "runs ansible-playbook --inventory host, --extra-vars setup_vars=/run/severino-hq-setup/setup.json --connection "
	want := map[string][]string{
		"controller probe": with(pass, "runs /usr/local/bin/hq-controller"),
		// A ring is heard from the doorbell's directory, and never rung.
		"controller apply": with(pass, "runs /usr/local/bin/hq-controller --apply", "reads /run/hq-doorbell of /run/severino-hq"),
		"controller glance": with(lent, "is found as severino-hq.role=glance", "256m, 128 processes", "joins host", "runs /usr/local/bin/hq-controller --glance",
			"reads /run/hq-bridge of severino-hq_severino_bridge"),
		// It faces the internet, and reaches HQ only by the events' bridge.
		"controller listen": with(lent, "is found as severino-hq.role=listener", "128m, 64 processes", "joins severino-hq-listener", "runs /usr/local/bin/hq-controller listen",
			"reads /run/hq-events-bridge of severino-hq_severino_events_bridge", "reads /run/secrets/local-events-token of /secrets/run/local-events-token", "writes /local"),
		"rehearsal probe": {roots, "256m, 128 processes", "joins host", "runs /usr/local/bin/hq-controller", "reads /run/hq-bridge of severino-hq-rehearsal-bridge",
			"reads /run/secrets/controller-connections.json of /run/severino-hq-rehearsal/probe/connections.json",
			"reads /run/secrets/controller-ssh of /run/severino-hq-rehearsal/probe/ssh", "writes /var/lib/severino-hq/acme of /run/severino-hq-rehearsal/probe/acme"},
		"automation worker of " + connections.ReadProfile: worker(connections.ReadProfile),
		"automation worker of " + change:                  worker(change),
		"renovate": {"4g, 512 processes", "joins severino-hq-renovate", "runs what it writes to /tmp", "runs as 12021", "env-file /spool/run/0.env",
			"reads /run/renovate/config.json of /lib/deploy/renovate/config.json", "writes /run/renovate/report of /spool/run/0.report",
			"writes /runner/cache of severino-hq-renovate-cache-example", "writes /home/ubuntu", "writes /opt/containerbase"},
		// The release phase is the web with its network taken away, and alone
		// keeps the database.
		"web":                     with(live, roots, "joins host"),
		"release phase":           with(live, "runs python manage.py release", "keeps the database before it migrates it"),
		"rehearsal web":           with(copied, roots),
		"rehearsal release phase": with(copied, "runs python manage.py release"),
		"rehearsal copy": {"512m, 512 processes", "runs ionice -c 3 python -c import sqlite3", "writes /data of severino-hq-rehearsal-data",
			"writes /src of severino-hq_severino_data"},
		"rehearsal copy's owner": {"512m, 512 processes", "cap-add CHOWN", "cap-add DAC_OVERRIDE", "runs as 0:0", "runs sh -c chown -R 10001:10001 /data",
			"writes /data of severino-hq-rehearsal-data"},
		"opened image": {"512m, 512 processes", "runs true"},
		"setup": {"1g, 512 processes", "is root on the host", "runs as 0", playbook + "community.docker.nsenter /lib/deploy/ansible/host.yml",
			"reads /lib/deploy/ansible", "reads /run/severino-hq-setup"},
		"setup check": {"1g, 512 processes", "runs as 0", playbook + "local --check --diff --tags files /lib/deploy/ansible/host.yml",
			"reads /lib", "reads /run/severino-hq-setup", "reads /sudoers.d", "reads /systemd", "reads /tmpfiles.d"},
	}

	found := containers(t)

	for name, box := range found {
		got, expected := granted(box.args), slices.Sorted(slices.Values(want[name]))
		if !slices.Equal(got, expected) {
			t.Errorf("%s:\n%s\nwant\n%s\n%q", name, strings.Join(got, "\n"), strings.Join(expected, "\n"), box.args)
		}
		for _, lost := range astray(name, box) {
			t.Errorf("%s: %s", name, lost)
		}
	}
	for name := range want {
		if found[name].args == nil {
			t.Errorf("nothing makes %s", name)
		}
	}
}

// granted is what docker's args give a container beyond the confined one.
func granted(args []string) []string {
	has := func(words ...string) bool {
		return strings.Contains(strings.Join(args, "\n")+"\n", "\n"+strings.Join(words, "\n")+"\n")
	}
	given := []string{value(args, "--memory") + ", " + value(args, "--pids-limit") + " processes"}
	add := func(when bool, what string) {
		if when {
			given = append(given, what)
		}
	}
	add(has("--privileged") && has("--pid", "host"), "is root on the host")
	add(!has("--privileged") && (!has("--cap-drop", "ALL") || !has("--security-opt", "no-new-privileges:true")), "may gain privilege")
	add(!has("--read-only"), "writes its root")
	add(!has("--pull", "never"), "fetches its image")
	add(!has("--network", "none"), "joins "+value(args, "--network"))
	add(value(args, "--user") == "", "runs as the image's user")
	add(!slices.Contains([]string{"", fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID)}, value(args, "--user")), "runs as "+value(args, "--user"))
	add(!strings.HasSuffix(value(args, "--tmpfs"), ",noexec,nosuid,nodev") && value(args, "--tmpfs") != "/tmp:noexec,nosuid,nodev", "runs what it writes to /tmp")
	for i, arg := range args {
		next := args[min(i+1, len(args)-1)]
		add(slices.Contains([]string{"--volume", "-v", "--device", "--restart", "--cap-add", "--group-add", "--env-file"}, arg), strings.TrimLeft(arg, "-")+" "+next)
		add(arg == "--label" && strings.HasPrefix(next, "severino-hq.role="), "is found as "+next)
		add(arg == "--env" && strings.HasPrefix(next, ClientKeyEnv+"="), "signs with a key in "+strings.TrimPrefix(next, ClientKeyEnv+"="))
		add(strings.Contains(arg, "docker.sock"), "reaches docker")
		add(arg == "--env" && strings.HasPrefix(next, "SEVERINO_SCHEMA_SNAPSHOT="), "keeps the database before it migrates it")
		add(arg == "--tmpfs" && !strings.HasPrefix(next, "/tmp:"), "holds in memory "+next)
		if arg != "--mount" {
			continue
		}
		mount, reads := strings.CutSuffix(next, ",readonly")
		source, target, _ := strings.Cut(mount, "target=")
		what := map[bool]string{true: "reads ", false: "writes "}[reads] + target
		if _, from, ok := strings.Cut(strings.TrimSuffix(source, ","), "source="); ok && from != target {
			what += " of " + from
		}
		add(true, what)
	}
	// What follows the image is the program's, after an entrypoint that
	// replaces the image's own.
	last := slices.IndexFunc(args, func(arg string) bool { return strings.HasPrefix(arg, "ghcr.io/") || arg == imageID })
	if runs, _, _ := strings.Cut(strings.TrimSpace(value(args[:last], "--entrypoint")+" "+strings.Join(args[last+1:], " ")), "\n"); runs != "" {
		given = append(given, "runs "+runs)
	}
	slices.Sort(given)
	return given
}

func within(p, dir string) bool {
	return p == dir || strings.HasPrefix(p, strings.TrimSuffix(dir, "/")+"/")
}

// astray is each path a container is told of where nothing is mounted, and
// each thing one of HQ's own programs is lent and never told of.
func astray(name string, box ran) []string {
	if slices.Contains(box.args, "--privileged") {
		return nil // Root on the host is told of the host's paths.
	}
	var lost, places []string
	for i, arg := range box.args {
		switch arg {
		case "--mount":
			_, target, _ := strings.Cut(box.args[i+1], "target=")
			target, _, _ = strings.Cut(target, ",")
			places = append(places, target)
		case "--tmpfs":
			place, _, _ := strings.Cut(box.args[i+1], ":")
			places = append(places, place)
		}
	}
	told := box.told()
	for variable, at := range told {
		if strings.HasPrefix(at, "/") && !slices.ContainsFunc(places, func(place string) bool { return within(at, place) }) {
			lost = append(lost, fmt.Sprintf("told %s=%s, where nothing is", variable, at))
		}
	}
	whole := strings.HasPrefix(name, "controller ") || strings.HasPrefix(name, "automation ")
	for _, place := range places {
		// A program is found by its path, never told of, and of what the web is
		// lent only a secret and the tailnet daemon are.
		if (whole || place == TailscaleRunDir || strings.HasPrefix(place, "/run/secrets/")) && place != "/tmp" && place != "/usr/bin/op" && !slices.ContainsFunc(slices.Collect(maps.Values(told)), func(at string) bool { return within(at, place) }) {
			lost = append(lost, "lent "+place+", and never told of it")
		}
	}
	return lost
}

// Each pass and each profile's worker is given the connections it uses and
// the identities of those alone: never another's credential, in any file it
// is lent, nor a key that lies beside one it is given.
func TestEachContainerHoldsItsOwnConnectionsAlone(t *testing.T) {
	type held struct{ refs, keys []string }
	controller := held{[]string{"example-dns", "example-events", "example-portainer", "example-ssh"}, []string{"example-dns.key", "example-ssh", "example-ssh.pub", "known_hosts"}}
	// Each worker reads of every login, which names no secret, so the read
	// profile's scan reports them all.
	logins := []string{"example-edge", "example-server", "example-server-change"}
	want := map[string]held{
		"controller probe":  controller,
		"controller apply":  controller,
		"controller glance": {[]string{"example-portainer", "example-ssh"}, []string{"example-ssh", "example-ssh.pub", "known_hosts"}},
		"controller listen": {[]string{"example-events"}, []string{"known_hosts"}},
		"automation worker of " + connections.ReadProfile: {logins, []string{"example-edge", "example-edge.pub", "example-server", "example-server.pub", "known_hosts"}},
		"automation worker of " + change:                  {logins, []string{"example-server-change", "example-server-change.pub", "known_hosts"}},
	}

	found := containers(t)

	for name, box := range found {
		given := want[name]
		if given.refs != nil {
			document, err := connections.Decode([]byte(box.files[controllerConnections] + box.files[automationConnections]))
			if err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			var refs []string
			for _, connection := range document.Connections {
				refs = append(refs, connection.Ref)
			}
			if !slices.Equal(refs, given.refs) {
				t.Errorf("%s is given the connections %v, want %v", name, refs, given.refs)
			}
			if keys := append(box.under(controllerSSH), box.under(automationSSH)...); !slices.Equal(keys, given.keys) {
				t.Errorf("%s holds the keys %v, want %v", name, keys, given.keys)
			}
		}
		for path, body := range box.files {
			for _, secret := range regexp.MustCompile(`sentinel-[a-z-]+`).FindAllString(body, -1) {
				if !slices.Contains(given.refs, strings.TrimPrefix(secret, "sentinel-")) {
					t.Errorf("%s is lent %s in %s", name, secret, path)
				}
			}
		}
	}
	for _, lent := range []struct{ name, path, body string }{
		{"controller probe", lentRoots, "ROOT\n"},
		{"controller listen", controllerLocalToken, "example-token-local"},
		{"automation worker of " + change, filepath.Join(automationToken, automationTokenName), "example-token-one"},
	} {
		if body := found[lent.name].files[lent.path]; body != lent.body {
			t.Errorf("%s finds %q at %s", lent.name, body, lent.path)
		}
	}
}
