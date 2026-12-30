package host

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// The host's own setup is the playbook SetupPlaybook, which the tree carries,
// run by the Ansible of the runner image the release pins (AutomationImage).
// Applied, it installs the release's units and tmpfiles rule, renders what
// host.json decides, and enables the units and starts all but those that
// start a controller pass, which Setup starts last; checked, it says what
// an apply would change, which is the unit half of verify.
//
// Its security properties:
//   - What runs is signed: the playbook came in the composition the deploy
//     verified and Sync sealed into the root-owned tree, and its engine is the
//     runner digest that composition pins, verified by the same cosign and
//     identity before it was pulled (pullVerified). Each container runs it by
//     digest with --pull never, and its own side has no network, so nothing is
//     fetched.
//   - The events Worker's runtime and its keys are the setup's too: the
//     runtime is the runner image's, so it is what that signature covers, and
//     each key is made in the setup's container, which has no network, and
//     kept in a directory root's alone (the tmpfiles rule), so no account on
//     the host reads one but in a container it is mounted into.
//   - An apply reaches the host through community.docker.nsenter, so each
//     module runs as root in the host's namespaces on the host's own python3,
//     systemctl and visudo: the reach of an install, which writes units and
//     starts them and so is root by its nature. The one directory it is lent
//     to write, the events Worker's runtime's, adds nothing to that.
//   - A check has no capability, no network and a read-only root, and is lent
//     only the tree and the directories the playbook writes, read-only and at
//     their own paths. So verify never acts on the host.
//   - host.json is read here, by ReadConfig, and only what it validated
//     reaches the playbook, in a file of root's that the playbook reads through
//     a lookup: Ansible renders a template held in an extra var or a vars file,
//     and never in a lookup's text, so a value holding a template is written
//     as it is.
//   - An apply's output goes to the private host log and a check's to its
//     caller, since a drop-in names the vault and the deploy's log is public.
const (
	SetupPlaybook = "deploy/ansible/host.yml"
	// setupBound is the longest a run of the playbook takes before its
	// container is removed: the render it starts and the preflights after it.
	setupBound = 15 * time.Minute
	// setupTmp is where an apply's modules stage themselves on the host.
	setupTmp = "/run/severino-hq-setup"
	// SetupLog is the private log of the setup asked for, and putBackLog of the
	// one that puts a host back after it failed, so why it failed stays.
	SetupLog   = "setup"
	putBackLog = "put-back"
)

// setupVars are the playbook's variables, each declared here once.
type setupVars struct {
	Tree           string       `json:"tree"`
	SystemdDir     string       `json:"systemd_dir"`
	TmpfilesDir    string       `json:"tmpfiles_dir"`
	SudoersDir     string       `json:"sudoers_dir"`
	WorkerdDir     string       `json:"workerd_dir"`
	KeysDir        string       `json:"keys_dir"`
	Shipped        []string     `json:"shipped"`
	Verified       []string     `json:"verified"`
	Wanted         []string     `json:"wanted"`
	PassStarters   []string     `json:"pass_starters"`
	RunOnce        []string     `json:"one_shots"`
	UnitNames      string       `json:"unit_names"`
	PrefixDropIns  string       `json:"prefix_drop_ins"`
	Background     []string     `json:"background"`
	SecretsUnit    string       `json:"secrets_unit"`
	WebUnit        string       `json:"web_unit"`
	WebSocketUnit  string       `json:"web_socket_unit"`
	AutomationUnit string       `json:"automation_unit"`
	HostProgram    string       `json:"host_program"`
	KeptLoad       string       `json:"kept_load"`
	Container      string       `json:"container"`
	Receiver       receiverVars `json:"receiver"`
	Host           hostVars     `json:"host"`
}

// hostVars is what the playbook renders of host.json.
type hostVars struct {
	Vault   string `json:"vault"`
	EnvItem string `json:"env_item"`
	// Settings are the names host.json sets, which the item may not set too.
	Settings []string `json:"settings"`
	// Connect and Runner are null on a host without one, for which the
	// playbook renders nothing and removes what it rendered before.
	Connect    *ConnectConfig `json:"connect"`
	Runner     *RunnerConfig  `json:"runner"`
	Automation bool           `json:"automation"`
	// LocalEvents is the address this host's events Worker answers its
	// senders on (LocalEventsConfig).
	LocalEvents string `json:"local_events"`
}

// SetupVariables is the variables for the playbook in tree, from the host's
// configuration, which must be readable and valid: what every run of it
// reads, and what the playbook's Molecule scenarios apply it with
// (deploy/ansible/molecule).
func (m *Machine) SetupVariables(ctx context.Context, tree string) ([]byte, error) {
	config, err := RequiredConfig(m.HostConfig)
	if err != nil {
		return nil, err
	}
	runner, err := m.runner(ctx, config)
	if err != nil {
		return nil, err
	}
	units := filepath.Join(tree, "deploy", "systemd")
	shipped, err := Shipped(units)
	if err != nil {
		return nil, err
	}
	verified, err := Verified(units, shipped)
	if err != nil {
		return nil, err
	}
	wanted, err := instancesNamed(units, shipped, "Wants")
	if err != nil {
		return nil, err
	}
	starters, err := passStarters(units)
	if err != nil {
		return nil, err
	}
	once, err := runOnce(units, shipped, append(slices.Clone(shipped), wanted...))
	if err != nil {
		return nil, err
	}
	// A unit's name, and a drop-in directory named for a prefix of HQ's unit
	// names cut at a dash, which reaches every unit with that prefix, with what
	// is in it.
	suffix := "(" + strings.ReplaceAll(strings.Join(unitSuffixes, "|"), ".", `\.`) + ")"
	return json.Marshal(setupVars{
		Tree: tree, SystemdDir: m.Systemd, TmpfilesDir: m.Tmpfiles, SudoersDir: m.Sudoers, WorkerdDir: m.WorkerdDir, KeysDir: LocalEventsKeys,
		Shipped: shipped, Verified: verified, Wanted: wanted, PassStarters: starters, RunOnce: once, UnitNames: "severino-hq[^/]*" + suffix + "$", PrefixDropIns: "severino-hq[^/]*-" + suffix + `\.d(/|$)`,
		Background: background, SecretsUnit: SecretsUnit, WebUnit: hostcore.WebUnit, WebSocketUnit: WebSocketUnit, AutomationUnit: AutomationUnit,
		HostProgram: HostProgram, KeptLoad: project.KeptLoad, Container: hostcore.Container, Receiver: m.receiverVars(),
		Host: hostVars{
			Vault: config.Vault, EnvItem: config.EnvItem, Settings: config.Settings.names(), Connect: config.Connect, Runner: runner,
			Automation: config.Automation != nil, LocalEvents: config.LocalEvents.Address(),
		},
	})
}

// setupVars writes SetupVariables to a file of its own in a directory of
// root's beneath Runtime, which its caller removes.
func (m *Machine) setupVars(ctx context.Context, tree string) (string, error) {
	vars, err := m.SetupVariables(ctx, tree)
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(m.Runtime, 0o755); err != nil {
		return "", err
	}
	dir, err := os.MkdirTemp(m.Runtime, "severino-hq-setup.")
	if err != nil {
		return "", err
	}
	path := filepath.Join(dir, "setup.json")
	if err := os.WriteFile(path, vars, 0o600); err != nil {
		return "", errors.Join(err, os.RemoveAll(dir))
	}
	return path, nil
}

// pinnedRunner is the runner image the tree at tree pins.
func pinnedRunner(tree string) (string, error) {
	pin, err := os.ReadFile(filepath.Join(tree, AutomationImage))
	if err != nil {
		return "", fmt.Errorf("couldn't find the image that runs setup: %w", err)
	}
	return Pinned(strings.TrimSpace(string(pin)))
}

// Setup applies the playbook in tree with image, tags narrowing it, its output
// in the private log named log. Its container acts on the host as root. A whole apply
// then starts what starts a controller pass, which the playbook leaves to it.
// A whole apply restarts each running service whose definition or what it
// reads at its start changed (restartChanged). It first makes HQ's signing key
// (prepareSecretKey) and the directories of the connections it keeps and of the
// events Worker's runtime, so no way onto a host applies units whose key or
// directory is missing.
func (m *Machine) Setup(ctx context.Context, image, tree, log string, tags ...string) error {
	if err := m.prepareSecretKey(); err != nil {
		return err
	}
	// The renderer's unit does not start without it on a host that keeps its
	// connections itself, even while it keeps none.
	if err := os.MkdirAll(m.KeptDir, 0o700); err != nil {
		return err
	}
	if err := os.MkdirAll(m.WorkerdDir, 0o755); err != nil { //nolint:gosec // G301: the Worker's own account runs the program in it
		return err
	}
	began := time.Now()
	label, play := "Host setup", []string{}
	if len(tags) > 0 {
		label += " (" + strings.Join(tags, ", ") + ")"
		play = append(play, "--tags", strings.Join(tags, ","))
	}
	if err := m.apply(ctx, image, tree, label, log, play...); err != nil || len(tags) > 0 {
		return err
	}
	if err := m.restartChanged(ctx, began); err != nil {
		return err
	}
	units := filepath.Join(tree, "deploy", "systemd")
	starters, err := passStarters(units)
	if err != nil {
		return err
	}
	return m.start(ctx, units, starters)
}

// RenewTLS applies the playbook's tls tag with the runner the tree pins:
// severino-hq-workerd-tls.timer's run, which issues the events Worker's
// certificate for its senders again in its window, a credential of the
// Worker's, so restartChanged restarts it on a new one. The programs are an
// install's, and its log is its own, so an install's stays.
func (m *Machine) RenewTLS(ctx context.Context, tree string) error {
	image, err := pinnedRunner(tree)
	if err != nil {
		return err
	}
	began := time.Now()
	if err := m.apply(ctx, image, tree, "Host setup (tls)", "tls", "--tags", "tls"); err != nil {
		return err
	}
	return m.restartChanged(ctx, began)
}

// apply runs the playbook in tree with image through nsenter, narrowed by the
// arguments narrows holds, its output in the private log named log and what
// became of it in the public one, as label.
func (m *Machine) apply(ctx context.Context, image, tree, label, log string, narrows ...string) error {
	play := append([]string{"--connection", "community.docker.nsenter"}, narrows...)
	playbook := filepath.Join(tree, filepath.Dir(SetupPlaybook))
	// The log ends with each task's seconds, slowest first (ansible.posix's
	// profile_tasks), which a check's report, written to stdout, cannot carry.
	box := container{privileged: true, mounts: []mount{readOnly(playbook, playbook)}, env: []string{
		"ANSIBLE_REMOTE_TMP=" + setupTmp,
		"ANSIBLE_CALLBACKS_ENABLED=ansible.posix.profile_tasks"}}
	// Only a whole apply installs the events Worker's runtime, which is too
	// large for nsenter, whose connection holds a file whole to send it.
	if len(narrows) == 0 {
		box.lend(writable(m.WorkerdDir, m.WorkerdDir))
	}
	return m.setupRun(ctx, image, tree, box, play, func(ctx context.Context, args []string) error {
		return m.private(ctx, label, log, "docker", args...)
	})
}

// SetupDrift is what an apply of the playbook in tree would change on this
// host, one line for each file, by the task that writes it, and one for each
// directory it would make, which stands for the files beneath it: the
// playbook run in check mode, in a container that reads and cannot write. It
// is the one check of the setup, which verify and `install --check` read: a
// faithful drift check of a host the playbook set up. Check mode cannot
// rehearse an apply, whose tasks act on what earlier ones did, so a release's
// apply is proven by its Molecule scenarios (deploy/ansible/molecule).
func (m *Machine) SetupDrift(ctx context.Context, tree string) ([]string, error) {
	image, err := pinnedRunner(tree)
	if err != nil {
		return nil, err
	}
	// copy (and template, through it) refuses a destination its process may
	// not write before it asks whether anything would change, even in check
	// mode, and a read-only mount is never writable. unsafe_writes is what
	// lets it past that refusal (ansible.builtin.copy's main); a check writes
	// nothing, so it only ever reads.
	box := container{env: []string{
		"ANSIBLE_REMOTE_TMP=/tmp/ansible/remote", "ANSIBLE_STDOUT_CALLBACK=ansible.posix.json", "ANSIBLE_JSON_INDENT=0",
		"ANSIBLE_UNSAFE_WRITES=1"}}
	// One this host lacks is a change the check names.
	for _, dir := range []string{tree, m.Systemd, m.Tmpfiles, m.Sudoers, m.WorkerdDir} {
		if _, err := os.Stat(dir); err == nil {
			box.lend(readOnly(dir, dir))
		}
	}
	play := []string{"--connection", "local", "--check", "--diff", "--tags", "files"}
	var report bytes.Buffer
	err = m.setupRun(ctx, image, tree, box, play, func(ctx context.Context, args []string) error {
		var said bytes.Buffer
		command := m.Command(ctx, "docker", args...)
		command.Stdout, command.Stderr = &report, &said
		if err := command.Run(); err != nil {
			// The report names the task that failed and why.
			return fmt.Errorf("the setup's check failed: %w: %s\n%s", err, strings.TrimSpace(said.String()), report.Bytes())
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return setupChanges(report.Bytes())
}

// setupLimits bound Ansible and each module it runs on the host, but not what
// a unit it starts uses, which is the unit's own.
var setupLimits = limits{memory: "1g", processes: 512}

// setupRun runs the playbook in tree with image in box as one run of HQ's,
// its variables file lent read-only at its own path. The container is removed
// at setupBound or when its caller stops waiting.
func (m *Machine) setupRun(ctx context.Context, image, tree string, box container, play []string, run func(context.Context, []string) error) error {
	vars, err := m.setupVars(ctx, tree)
	if err != nil {
		return err
	}
	defer os.RemoveAll(filepath.Dir(vars))
	own := m.beginRun()
	defer own.end()
	ctx, cancel := context.WithTimeout(ctx, setupBound)
	defer cancel()
	box.name, box.image, box.label, box.background = fresh("setup"), image, own.label(), true
	box.user, box.limits = "0", setupLimits
	box.lend(readOnly(filepath.Dir(vars), filepath.Dir(vars)))
	box.tell("ANSIBLE_CONFIG", filepath.Join(tree, filepath.Dir(SetupPlaybook), "ansible.cfg"))
	box.tell("ANSIBLE_HOME", "/tmp/ansible")
	box.tell("ANSIBLE_LOCAL_TEMP", "/tmp/ansible/local")
	box.program = "ansible-playbook"
	box.args = append(append([]string{"--inventory", "host,", "--extra-vars", "setup_vars=" + vars}, play...), filepath.Join(tree, SetupPlaybook))
	defer m.remove(ctx, box.name)
	return run(ctx, box.arguments())
}

// setupResult is one task's result on the host, as ansible.posix.json writes
// it: a loop's results each carry their own label.
type setupResult struct {
	Changed bool   `json:"changed"`
	Dest    string `json:"dest"`
	Path    string `json:"path"`
	Results []struct {
		Changed bool   `json:"changed"`
		Label   string `json:"_ansible_item_label"`
	} `json:"results"`
}

// setupChanges is each change a check's report names, as "task: path".
func setupChanges(report []byte) ([]string, error) {
	var read struct {
		Plays []struct {
			Tasks []struct {
				Task struct {
					Name string `json:"name"`
				} `json:"task"`
				Hosts map[string]setupResult `json:"hosts"`
			} `json:"tasks"`
		} `json:"plays"`
	}
	if err := json.Unmarshal(report, &read); err != nil {
		return nil, errors.New("the setup's check wrote no report")
	}
	var changes []string
	for _, play := range read.Plays {
		for _, task := range play.Tasks {
			for _, result := range task.Hosts {
				for _, item := range result.Results {
					if item.Changed {
						changes = append(changes, task.Task.Name+": "+item.Label)
					}
				}
				if result.Changed && len(result.Results) == 0 {
					changes = append(changes, task.Task.Name+": "+result.Dest+result.Path)
				}
			}
		}
	}
	slices.Sort(changes)
	return changes, nil
}
