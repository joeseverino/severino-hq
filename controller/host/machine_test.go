package host

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// imageID is the fake image's ID, which docker reports for every image.
const imageID = "sha256:1111111111111111111111111111111111111111111111111111111111111111"

// running is the image a host runs before a deploy.
const running = "ghcr.io/joeseverino/severino-hq/composition@" + digest

// signedBy is the command root's cosign is asked with: GitHub's issuer, and
// the one workflow that may sign what this host runs.
const signedBy = "/verifier/cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp " +
	`^https://github\.com/joeseverino/severino-hq/\.github/workflows/compose\.yml@refs/heads/main$ `

// setupCall is the start of every run of the host's playbook.
const setupCall = "docker run --pull never --rm --name severino-hq-setup-"

// fakeHost is a deploy host: the files under root, and what its docker and
// systemd hold, which the programs hq-host runs there read and change.
type fakeHost struct {
	hosttest.Programs
	t    *testing.T
	root string
	// image is /app in the image being deployed.
	image string
	// rehearsal is how the image answers its rehearsal.
	rehearsal rehearsal
	// fail is each command, by the start of its line, that fails.
	fail []string
	// failSays is what each failing command writes to stderr, and the status
	// a failed unit leaves; failExit is how its main process exited.
	failSays string
	failExit int
	// active is each unit systemd runs, and enabled each it starts at a boot,
	// its file there or not.
	active  []string
	enabled map[string]bool
	running string
	// source is the source label of the image HQ runs.
	source  string
	out     bytes.Buffer
	machine *Machine
	// on is what each command, by the start of its line, does to the host as
	// it runs.
	on map[string]func()
	// files is what an image holds outside /app, by image then path. An image
	// it names has only those; one it does not holds any file asked for.
	files map[string]map[string]string
	// images is docker's image store, by reference, made each volume a deploy
	// made, trusted each image cosign verified, and containers the image each
	// container uses.
	images, made, trusted map[string]bool
	containers            map[string]string
	// runners, runnerUser and sudoRules are the Actions runner units, the
	// account the one runs as, and what root's `sudo -l -U` lists for it.
	runners    []string
	runnerUser string
	sudoRules  string
}

// sudoListing is sudo-rs's listing of an account's rules, as root sees it.
const sudoListing = "Matching Defaults entries for %[1]s on example:\n    env_reset, secret-marker-example\n\nUser %[1]s may run the following commands on example:\n%[2]s"

// Unit is what the host's systemd states of a unit: a sign probe as its last
// start left it, and the Actions runner's account.
func (f *fakeHost) Unit(ctx context.Context, name string) (Unit, error) {
	return statedUnits{
		SignProbeOf(SignWeb):             {LoadState: "loaded", ExecMainStatus: f.failExit, StatusText: f.failSays},
		SignProbeOf(SignController):      {LoadState: "loaded", ExecMainStatus: f.failExit, StatusText: f.failSays},
		"actions.runner.example.service": {LoadState: "loaded", User: f.runnerUser},
	}.Unit(ctx, name)
}

func (f *fakeHost) Loaded(context.Context, string) ([]string, error) { return f.runners, nil }

// command holds a docker run or create to the label of a run registered as
// the container is made, which is what makes it HQ's own to a pass that finds
// it (RunsDir), and runs it without: the label differs each time.
func (f *fakeHost) command(ctx context.Context, name string, args ...string) *hostcore.Cmd {
	if name == "docker" && (args[0] == "run" || args[0] == "create") {
		label := slices.IndexFunc(args, func(arg string) bool { return strings.HasPrefix(arg, "--label="+RunLabel+"=") })
		if label < 0 {
			f.t.Errorf("a container is not labeled as a run of HQ's: %v", args)
			return f.Command(ctx, name, args...)
		}
		if _, nonce, _ := strings.Cut(args[label], RunLabel+"="); !exists(filepath.Join(f.machine.Runs, nonce)) {
			f.t.Errorf("a container is labeled with no registered run: %v", args)
		}
		args = slices.Delete(slices.Clone(args), label, label+1)
	}
	return f.Command(ctx, name, args...)
}

// answer is what each command an install or a deploy runs does here.
func (f *fakeHost) answer(c hosttest.Call) error {
	for start, do := range f.on {
		if c.Is(start) {
			do()
		}
	}
	if c.Is(f.fail...) {
		return c.Fails(f.failSays)
	}
	if held, err := f.rehearsal.answer(c); held {
		return err
	}
	last := c.Args[len(c.Args)-1]
	switch {
	case c.Is(signedBy):
		f.trusted[last] = true
	case c.Args[0] == "systemctl":
		return f.systemctl(c, last)
	case c.Args[0] == "docker":
		return f.docker(c, last)
	case c.Line == "sudo -n -l -U "+f.runnerUser:
		return c.Says(f.sudoRules)
	case c.Is("cp -a "):
		return os.CopyFS(last, os.DirFS(c.Args[2]))
	case c.Is("sqlite3 "):
		return c.Runs()
	}
	return nil
}

func (f *fakeHost) systemctl(c hosttest.Call, unit string) error {
	switch c.Args[1] {
	case "is-active":
		if !slices.Contains(f.active, unit) {
			return c.Exits(3, "", "")
		}
	case "stop":
		f.stop(func(held string) bool { return slices.Contains(c.Args[2:], held) })
	case "restart":
		if unit == hostcore.WebUnit {
			if release := strings.TrimSpace(text(f.machine.ReleasePath())); release != "" {
				f.running = release
			}
			f.stop(func(held string) bool { return strings.Contains(f.installed(held), "PartOf="+unit) })
		}
		f.start(unit)
	case "start":
		f.start(unit)
	}
	return nil
}

// installed is the unit's file as the host's systemd holds it.
func (f *fakeHost) installed(unit string) string {
	return text(filepath.Join(f.machine.Systemd, unit))
}

func (f *fakeHost) stop(held func(unit string) bool) { f.active = slices.DeleteFunc(f.active, held) }

// start leaves unit running, unless it is a service that ends.
func (f *fakeHost) start(unit string) {
	body := f.installed(unit)
	ends := strings.HasSuffix(unit, ".service") && (body == "" || strings.Contains(body, "Type=oneshot"))
	if !ends && !slices.Contains(f.active, unit) {
		f.active = append(f.active, unit)
	}
}

func (f *fakeHost) docker(c hosttest.Call, last string) error {
	switch {
	case c.Is(setupCall) && strings.Contains(c.Line, " --check "):
		return c.Says(`{"plays": [], "stats": {}}`)
	case c.Is(setupCall):
		f.setUp(strings.Contains(c.Line, " --tags web "))
	case c.Is("docker inspect --format {{println .Config.Image}}"):
		return c.Says(f.running + "\n" + f.source)
	case c.Is("docker inspect --format {{.Image}}"):
		return c.Says(imageID + "\n")
	case c.Is("docker create"):
		image := c.Args[len(c.Args)-2]
		if image != imageID && !f.images[image] {
			return c.Fails("No such image: " + image)
		}
		container := fmt.Sprintf("c%d", len(f.Calls()))
		f.containers[container] = image
		return c.Says(container + "\n")
	case c.Is("docker image prune --all --force"):
		used := slices.Collect(maps.Values(f.containers))
		maps.DeleteFunc(f.images, func(image string, _ bool) bool { return !slices.Contains(used, image) })
	case c.Is("docker rm --force "):
		delete(f.containers, last)
	case c.Is("docker pull "):
		// Only what the source's own workflow signed is ever fetched.
		if !f.trusted[last] && last != running {
			f.t.Errorf("%s is pulled, and its signature was never verified", last)
		}
		f.images[last] = true
	case c.Is("docker volume create"):
		f.made[last] = true
	case c.Is("docker volume rm"):
		maps.DeleteFunc(f.made, func(volume string, _ bool) bool { return slices.Contains(c.Args, volume) })
	case c.Is("docker volume inspect"):
		return c.Says(filepath.Join(f.root, "volumes", last) + "\n")
	case c.Is("docker image inspect"):
		if last != imageID && !f.images[last] {
			return c.Fails("No such image: " + last)
		}
		return c.Says(imageID + "\n")
	case c.Is("docker cp"):
		// A path under /app is the fake image's; anything else is one file.
		container, path, _ := strings.Cut(c.Args[len(c.Args)-2], ":")
		if item, ok := strings.CutPrefix(path, "/app/"); ok {
			return copied(filepath.Join(f.image, item), last)
		}
		body := "#!/bin/sh\n"
		if held, named := f.files[f.containers[container]]; named {
			if body, named = held[path]; !named {
				return c.Fails("Could not find the file " + path)
			}
		}
		return os.WriteFile(last, []byte(body), 0o600)
	}
	return nil
}

// setUp is what the playbook of the tree does to the host: its units
// installed, a unit it does not ship retired, and each timer, and each unit
// that goes with HQ, started, but for what starts a controller pass. A drop-in it does not ship is the host's own. Its
// web tag installs the web's unit and the drop-ins alone.
func (f *fakeHost) setUp(web bool) {
	shipped, err := Shipped(f.machine.UnitDir())
	if err != nil {
		f.t.Fatal(err)
	}
	starters, _ := passStarters(f.machine.UnitDir())
	installed, _ := f.machine.installedUnits()
	for name := range installed {
		if !web && !strings.Contains(name, "/") && !slices.Contains(shipped, name) {
			_ = os.Remove(filepath.Join(f.machine.Systemd, name))
			f.stop(func(unit string) bool { return unit == name })
			delete(f.enabled, name)
		}
	}
	for _, name := range shipped {
		if web && name != hostcore.WebUnit && !strings.Contains(name, "/") {
			continue
		}
		put(f.t, filepath.Join(f.machine.Systemd, name), text(filepath.Join(f.machine.UnitDir(), name)))
		if !web && !slices.Contains(starters, name) && (strings.HasSuffix(name, ".timer") || strings.Contains(f.installed(name), "PartOf=")) {
			f.enabled[name] = true
			f.start(name)
		}
	}
}

// copied copies one file or tree to a name that holds nothing.
func copied(from, to string) error {
	info, err := os.Stat(from)
	if err != nil {
		return err
	}
	if info.IsDir() {
		return os.CopyFS(to, os.DirFS(from))
	}
	return os.WriteFile(to, []byte(text(from)), info.Mode().Perm())
}

// put writes body at path, its directories made.
func put(t testing.TB, path, body string) {
	t.Helper()
	if err := errors.Join(os.MkdirAll(filepath.Dir(path), 0o755), os.WriteFile(path, []byte(body), 0o600)); err != nil {
		t.Fatal(err)
	}
}

// text is what the file at path holds, "" where there is none.
func text(path string) string {
	data, _ := os.ReadFile(path)
	return string(data)
}

func exists(path string) bool {
	_, err := os.Lstat(path)
	return err == nil
}

// released is a host whose recorded release is running.
func released(t *testing.T) *fakeHost {
	t.Helper()
	f := newFakeHost(t)
	put(t, f.machine.ReleasePath(), running+"\n")
	return f
}

func newFakeHost(t *testing.T) *fakeHost {
	t.Helper()
	root := t.TempDir()
	lib := filepath.Join(root, "lib")
	f := &fakeHost{t: t, root: root, image: filepath.Join(root, "image", "app"),
		images: map[string]bool{running: true, keptRunner: true, next: true}, made: map[string]bool{}, trusted: map[string]bool{}, containers: map[string]string{}, enabled: map[string]bool{},
		runners: []string{"actions.runner.example.service"}, runnerUser: "deployer",
		sudoRules: fmt.Sprintf(sudoListing, "deployer", "    (root) NOPASSWD: "+filepath.Join(lib, "deploy", "bin", "hq-host")+" deploy *\n")}
	f.Answer = f.answer
	f.machine = &Machine{
		Lib:        lib,
		Systemd:    filepath.Join(root, "systemd"),
		Tmpfiles:   filepath.Join(root, "tmpfiles.d"),
		Sudoers:    filepath.Join(root, "sudoers.d"),
		LogDir:     filepath.Join(root, "log"),
		State:      filepath.Join(root, "state"),
		Seal:       filepath.Join(root, "seal"),
		SealPublic: filepath.Join(root, "state", "seal", "public.key"),
		Runtime:    filepath.Join(root, "run"),
		Backups:    filepath.Join(root, "backups"),
		Runs:       filepath.Join(root, "run", "severino-hq-runs"),
		HostConfig: filepath.Join(root, "host.json"),
		Out:        &f.out,
		Command:    f.command, Units: f,
		Programs: func(ctx context.Context) error { return f.command(ctx, "install-programs").Run() },
		Own:      func(string) error { return nil },
		Owner:    func(*os.Root, string) error { return nil },
		Lend:     func(string) error { return nil },
	}
	t.Cleanup(func() {
		if left, _ := os.ReadDir(f.machine.Runs); len(left) != 0 {
			t.Errorf("runs outlived the work they registered for: %v", left)
		}
	})
	for _, dir := range []string{"systemd", "run/severino-hq", "run/severino-hq-secrets", "sudoers.d", "acme", "seal", "state/seal"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	put(t, f.machine.HostConfig, hostJSON)
	for name, body := range map[string]string{
		"severino-hq-web.service":                               "[Service]\nExecStart=/bin/true\n\n[Install]\nWantedBy=multi-user.target\n",
		"severino-hq-secrets.service":                           "[Service]\nExecStart=/bin/true\n",
		"severino-hq-secrets.service.d/10-root-owned-exec.conf": "[Service]\n",
		"severino-hq-secrets.timer":                             "[Timer]\nOnBootSec=30s\n",
		"severino-hq-controller.service":                        "[Service]\nExecStart=/bin/true\n",
		"severino-hq-ring@.path":                                "[Path]\nPathExists=/run/severino-hq/%i-doorbell\nUnit=severino-hq-%i.service\n",
		"paths.target.d/severino-hq-ring.conf":                  "[Unit]\nWants=severino-hq-ring@controller.path\n",
	} {
		f.ship(name, body)
	}
	put(t, filepath.Join(lib, "deploy", "tmpfiles", "severino-hq.conf"), "d /run/severino-hq 0755 10001 10001 -\n")
	// The image ships the same tree, its programs and a marker of its own.
	if err := copied(filepath.Join(lib, "deploy"), filepath.Join(f.image, "deploy")); err != nil {
		t.Fatal(err)
	}
	put(t, filepath.Join(lib, AutomationImage), keptRunner+"\n")
	for name, body := range map[string]string{
		"deploy/bin/hq-host":        "#!/bin/sh\n",
		SetupPlaybook:               "- hosts: all\n",
		AutomationImage:             runnerImage + "\n",
		"hq/config/synced-release":  "next's",
		"hq/config/controller.json": "{}\n",
		// The registry the repository carries, which the release's rehearsal
		// reads its required variables from.
		project.RegistryFile: text(filepath.Join("..", "..", filepath.FromSlash(project.RegistryFile))),
	} {
		put(t, filepath.Join(f.image, name), body)
	}
	return f
}

// ship puts a unit in the installed tree.
func (f *fakeHost) ship(name, body string) {
	put(f.t, filepath.Join(f.machine.UnitDir(), name), body)
}

func isSetup(call string) bool { return strings.HasPrefix(call, setupCall) }

// setups is each run of the setup playbook that applies, in order.
func (f *fakeHost) setups() []string {
	return slices.DeleteFunc(f.Lines(), func(call string) bool { return !isSetup(call) || !strings.Contains(call, " --privileged ") })
}

func (f *fakeHost) called(start string) bool { return f.index(start) >= 0 }

func (f *fakeHost) index(start string) int {
	return slices.IndexFunc(f.Lines(), func(call string) bool { return strings.HasPrefix(call, start) })
}

func (f *fakeHost) before(t *testing.T, first, second string) {
	t.Helper()
	if a, b := f.index(first), f.index(second); a < 0 || b < 0 || a > b {
		t.Errorf("%q does not come before %q:\n%s", first, second, strings.Join(f.Lines(), "\n"))
	}
}
