package host

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"maps"
	"os"
	"os/exec"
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

// builtAt is when the fake images were built, as docker says it.
const builtAt = "2030-01-02T03:04:06Z"

// running is the image a host runs before a deploy.
const running = "ghcr.io/joeseverino/severino-hq/composition@" + digest

// signedBy is the command root's cosign is asked with: GitHub's issuer, the
// one workflow that may sign what this host runs, and the one repository and
// ref a run that calls it may be of.
const signedBy = "/verifier/cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp " +
	`^https://github\.com/joeseverino/severino-hq/\.github/workflows/compose\.yml@refs/heads/main$ ` +
	"--certificate-github-workflow-repository joeseverino/severino-hq --certificate-github-workflow-ref refs/heads/main "

// handover is the release's own hq-host, run in the deploy's place.
const handover = "/hq-host release "

// setupCall is the start of every run of the host's playbook.
const setupCall = "docker run --pull never --rm --name severino-hq-setup-"

// fakeHost is a deploy host: the files under root, and what its docker and
// systemd hold, which the programs hq-host runs there read and change. A
// secret on any command line, and a container docker would refuse or one that
// runs before what confines it, fails the test whatever it is of.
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
	// told is what docker inspect shows of what the web that runs was told as
	// it started: host.json's address and settings then.
	told string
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
	// built is when an image was built, by reference, builtAt where not named.
	built map[string]string
	// images is docker's image store, by reference, made each volume a deploy
	// made, trusted each image cosign verified, and containers the image each
	// container uses.
	images, made, trusted map[string]bool
	containers            map[string]string
	// runners, runnerUser and sudoRules are the Actions runner units, the
	// account the one runs as, and what root's `sudo -l -U` lists for it.
	runners []string
	// handed is the release's own hq-host, as the deploy hands over to it.
	handed     *exec.Cmd
	runnerUser string
	sudoRules  string
	// ran is each container run, networks what docker says of each network, and
	// tables what nft was last given for each table.
	ran              []ran
	networks, tables map[string]string
}

// ran is a container as docker is asked to run it, and each file it found
// lent to it while it ran, by its path inside.
type ran struct {
	args  []string
	files map[string]string
}

// under is the name of each file lent in the directory dir, in order.
func (r ran) under(dir string) []string {
	var names []string
	for path := range r.files {
		if name, ok := strings.CutPrefix(path, dir+"/"); ok {
			names = append(names, name)
		}
	}
	slices.Sort(names)
	return names
}

// told is what the container is told, by each variable's name.
func (r ran) told() map[string]string {
	env := map[string]string{}
	for i, arg := range r.args {
		if arg == "--env" {
			name, value, _ := strings.Cut(r.args[i+1], "=")
			env[name] = value
		}
	}
	return env
}

// value is what follows flag in args, "" where it is not there.
func value(args []string, flag string) string {
	if i := slices.Index(args, flag); i >= 0 {
		return args[i+1]
	}
	return ""
}

// keep keeps a container as it runs, held to what docker and the kernel
// hold one to: a mount's source is there, and a network an egress table
// confines has its table loaded first. The file its environment is read from
// is root's alone.
func (f *fakeHost) keep(args []string) {
	box := ran{args: args, files: map[string]string{}}
	for i, arg := range args {
		source, target, ok := bind(arg)
		if i == 0 || args[i-1] != "--mount" || !ok || !strings.HasPrefix(source, f.root) {
			continue
		}
		if err := filepath.WalkDir(source, func(path string, entry os.DirEntry, err error) error {
			if path == f.machine.Lib {
				return filepath.SkipDir // The tree is the image's own.
			}
			if err == nil && entry.Type().IsRegular() {
				inside, _ := filepath.Rel(source, path)
				box.files[filepath.Join(target, inside)] = text(path)
			}
			return err
		}); err != nil {
			f.t.Errorf("a container is lent what is not there: %v", err)
		}
	}
	for _, confined := range []confinement{renovateEgress, automationEgress, listenerEgress} {
		if value(args, "--network") == confined.network && f.tables[confined.table] == "" {
			f.t.Errorf("a container runs on %s, and its egress table is not loaded", confined.network)
		}
	}
	if env := value(args, "--env-file"); env != "" {
		if info, err := os.Lstat(env); err != nil || info.Mode().Perm() != 0o400 {
			f.t.Errorf("the environment file is %v (%v)", info, err)
		}
		box.files["--env-file"] = text(env)
	}
	f.ran = append(f.ran, box)
}

// network is what docker says of a network made as args ask.
func network(args []string) string {
	bridge, _ := strings.CutPrefix(value(args, "--opt"), bridgeName+"=")
	return fmt.Sprintf(`{"Name":%q,"Driver":%q,"EnableIPv6":%t,"IPAM":{"Config":[{"Subnet":%q}]},"Options":{%q:%q}}`,
		args[len(args)-1], value(args, "--driver"), !slices.Contains(args, "--ipv6=false"), value(args, "--subnet"), bridgeName, bridge)
}

// secrets is the start of each secret the tests hold.
var secrets = []string{"sentinel", exampleToken, "example-token-"}

// sudoListing is sudo-rs's listing of an account's rules, as root sees it.
const sudoListing = "Matching Defaults entries for %[1]s on example:\n    env_reset, secret-marker-example\n\nUser %[1]s may run the following commands on example:\n%[2]s"

// asked is the start of the call each question of systemd is kept as, among
// the programs the host runs, so it fails in turn as they do.
const asked = "systemd unit "

// Unit is what the host's systemd states of a unit: a sign probe as its last
// start left it, the Actions runner's account, and each as it runs, a oneshot
// activating until it ends.
func (f *fakeHost) Unit(ctx context.Context, name string) (Unit, error) {
	if err := f.Command(ctx, "systemd", "unit", name).Run(); err != nil {
		return Unit{}, err
	}
	unit, err := statedUnits{
		SignProbeOf(SignWeb):        {LoadState: "loaded", ExecMainStatus: f.failExit, StatusText: f.failSays},
		SignProbeOf(SignController): {LoadState: "loaded", ExecMainStatus: f.failExit, StatusText: f.failSays},
	}.Unit(ctx, name)
	if slices.Contains(f.runners, name) {
		unit.LoadState, unit.User = "loaded", f.runnerUser
	}
	switch {
	case !slices.Contains(f.active, name):
		unit.ActiveState = "inactive"
	case strings.Contains(f.installed(name), "Type=oneshot") && !strings.Contains(f.installed(name), "RemainAfterExit=yes"):
		unit.ActiveState = "activating"
	default:
		unit.ActiveState = "active"
	}
	return unit, err
}

func (f *fakeHost) Loaded(context.Context, string) ([]string, error) { return f.runners, nil }

// command holds a docker run or create to the label of a run registered as
// the container is made, which is what makes it HQ's own to a pass that finds
// it (RunsDir), and runs it without: the label differs each time.
func (f *fakeHost) command(ctx context.Context, name string, args ...string) *hostcore.Cmd {
	for _, held := range secrets {
		if strings.Contains(strings.Join(args, " "), held) {
			f.t.Errorf("a secret is on a command line: %s %q", name, args)
		}
	}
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
	if c.Is("docker run ") {
		f.keep(c.Args[1:])
	}
	if held, err := f.rehearsal.answer(c); held {
		return err
	}
	last := c.Args[len(c.Args)-1]
	switch {
	case strings.Contains(c.Line, handover):
		f.handed = c.Cmd
	case c.Is(signedBy):
		f.trusted[last] = true
	case c.Args[0] == "systemctl":
		return f.systemctl(c, last)
	case c.Args[0] == "docker":
		return f.docker(c, last)
	case c.Line == "sudo -n -l -U "+f.runnerUser:
		return c.Says(f.sudoRules)
	case c.Line == "nft -f -":
		rules := c.Given()
		f.tables[strings.Fields(rules)[2]] = rules
	case c.Is("diff "):
		return c.Runs()
	case c.Is("cp -a "):
		return os.CopyFS(last, os.DirFS(c.Args[2]))
	case c.Is("cp "):
		return copied(c.Args[len(c.Args)-2], last)
	}
	return nil
}

func (f *fakeHost) systemctl(c hosttest.Call, unit string) error {
	switch c.Args[1] {
	case "stop":
		f.stop(func(held string) bool { return slices.Contains(c.Args[2:], held) })
	case "restart":
		if unit == hostcore.WebUnit {
			if release := strings.TrimSpace(text(f.machine.ReleasePath())); release != "" {
				f.running = release
			}
			f.stop(func(held string) bool { return strings.Contains(f.installed(held), "PartOf="+unit) })
			if strings.Contains(f.installed(unit), "Requires="+WebSocketUnit) {
				f.start(WebSocketUnit)
			}
			f.tell()
		}
		f.start(unit)
	case "start":
		f.start(unit)
	}
	return nil
}

// tell has the web start on what host.json says now.
func (f *fakeHost) tell() {
	config, _ := LoadConfig(f.machine.HostConfig)
	f.told = AddressEnv + "=" + config.Address + "\n"
	for _, name := range config.Settings.names() {
		f.told += name + "=" + config.Settings[name] + "\n"
	}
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
	case c.Is("docker run ") && strings.HasPrefix(value(c.Args, "--name"), "severino-hq-backup-"):
		// The image's own python and SQLite, on the volume it is lent.
		script := slices.Index(c.Args, "-c")
		script += slices.Index(c.Args[script+1:], "-c") + 1
		args := slices.Clone(c.Args[script:])
		for i := range args[2:] {
			args[i+2] = filepath.Join(f.data(), strings.TrimPrefix(args[i+2], "/data"))
		}
		if out, err := exec.CommandContext(f.t.Context(), "python3", args...).CombinedOutput(); err != nil {
			return c.Fails(string(out))
		}
	case c.Is(setupCall) && strings.Contains(c.Line, " --check "):
		return c.Says(`{"plays": [], "stats": {}}`)
	case c.Is(setupCall):
		f.setUp(strings.Contains(c.Line, " --tags web "))
	case c.Line == "docker inspect --format "+startedShown+" "+hostcore.Container:
		if f.told == "" {
			return c.Fails("no such container")
		}
		return c.Says(f.told)
	case c.Line == "docker inspect --format {{.State.Health.Status}} "+hostcore.Container:
		return c.Says("healthy")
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
	case c.Is("docker image ls --all --digests "):
		var listed strings.Builder
		for image := range f.images {
			fmt.Fprintln(&listed, untagged(image))
		}
		return c.Says(listed.String())
	case c.Is("docker image rm "):
		used := slices.Collect(maps.Values(f.containers))
		maps.DeleteFunc(f.images, func(image string, _ bool) bool {
			return slices.Contains(c.Args[3:], untagged(image)) && !slices.Contains(used, image)
		})
		if slices.ContainsFunc(used, func(image string) bool { return slices.Contains(c.Args[3:], image) }) {
			return c.Fails("conflict: a container is using its referenced image")
		}
	case c.Is("docker rm --force "):
		delete(f.containers, last)
	case c.Is("docker pull "):
		// Only what the source's own workflow signed is ever fetched.
		if !f.trusted[last] && last != running {
			f.t.Errorf("%s is pulled, and its signature was never verified", last)
		}
		f.images[last] = true
	case c.Is("docker network create "):
		f.networks[last] = network(c.Args)
	case c.Is("docker network inspect "):
		if f.networks[last] == "" {
			return c.Fails("network " + last + " not found")
		}
		return c.Says(f.networks[last])
	case c.Is("docker volume create"):
		f.made[last] = true
	case c.Is("docker volume rm"):
		maps.DeleteFunc(f.made, func(volume string, _ bool) bool { return slices.Contains(c.Args, volume) })
	case c.Is("docker volume inspect"):
		return c.Says(filepath.Join(f.root, "volumes", last) + "\n")
	case c.Is("docker image inspect --format {{.Created}}"):
		if at, named := f.built[last]; named {
			return c.Says(at + "\n")
		}
		return c.Says(builtAt + "\n")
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

// untagged is image as docker lists one pulled by its digest, under no tag.
func untagged(image string) string { return strings.Replace(image, ":1.2.3@", "@", 1) }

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
		if web && name != hostcore.WebUnit && name != WebSocketUnit && !strings.Contains(name, "/") {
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

// linked has the directory of the controller's state be elsewhere, and a link
// where it was, as a release that keeps it in a place of its own leaves it for
// this one.
func (f *fakeHost) linked() {
	f.t.Helper()
	kept := filepath.Join(f.root, "kept")
	if err := errors.Join(os.Rename(kept, kept+"-elsewhere"), os.Symlink(kept+"-elsewhere", kept)); err != nil {
		f.t.Fatal(err)
	}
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
		networks: map[string]string{}, tables: map[string]string{},
		runners: []string{"actions.runner.example.service"}, runnerUser: "deployer",
		sudoRules: fmt.Sprintf(sudoListing, "deployer", "    (root) NOPASSWD: "+filepath.Join(lib, "deploy", "bin", "hq-host")+" deploy *, "+filepath.Join(lib, "deploy", "bin", "hq-host")+" rehearse *\n")}
	f.Answer = f.answer
	f.machine = &Machine{
		Lib:        lib,
		Systemd:    filepath.Join(root, "systemd"),
		Tmpfiles:   filepath.Join(root, "tmpfiles.d"),
		Sudoers:    filepath.Join(root, "sudoers.d"),
		SSH:        filepath.Join(root, "ssh"),
		LogDir:     filepath.Join(root, "log"),
		State:      filepath.Join(root, "state"),
		Seal:       filepath.Join(root, "kept", "seal"),
		SealPublic: filepath.Join(root, "state", "seal", "public.key"),
		ACME:       filepath.Join(root, "kept", "acme"),
		SecretKey:  filepath.Join(root, "kept", "django.key"),
		KeptDir:    filepath.Join(root, "kept", "connections"),
		AppEnv:     filepath.Join(root, "run", "severino-hq-secrets", "web", hostcore.AppEnvName),
		Roots:      filepath.Join(root, "roots.pem"),
		Runtime:    filepath.Join(root, "run"),
		Backups:    filepath.Join(root, "backups"),
		Runs:       filepath.Join(root, "run", "severino-hq-runs"),
		HostConfig: filepath.Join(root, "host.json"),
		WorkerdDir: filepath.Join(root, "workerd"),
		Out:        &f.out,
		Command:    f.command, Units: f,
		Own:   func(string) error { return nil },
		Owner: func(*os.Root, string) error { return nil },
		Lend:  func(string) error { return nil },
	}
	t.Cleanup(func() {
		if left, _ := os.ReadDir(f.machine.Runs); len(left) != 0 {
			t.Errorf("runs outlived the work they registered for: %v", left)
		}
	})
	for _, dir := range []string{"systemd", "tmpfiles.d", "run/severino-hq", "run/severino-hq-secrets", "sudoers.d", "workerd", "kept/acme", "kept/seal", "state/seal"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	put(t, f.machine.HostConfig, hostJSON)
	put(t, f.machine.Roots, "ROOT\n")
	f.tell()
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
	put(t, filepath.Join(lib, SetupPlaybook), "- hosts: all\n")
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
