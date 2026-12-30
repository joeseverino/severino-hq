package host

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
)

// Verify reports where the host differs from the release HQ runs: the tree
// against that image, file for file and byte for byte; whatever the release's
// setup would change (SetupDrift); and the Actions runner's sudo rules
// against the ones HQ renders. It changes
// nothing. An empty answer is a host that is what its release says.
func (m *Machine) Verify(ctx context.Context) ([]string, error) {
	running, err := m.Command(ctx, "docker", "inspect", "--format", "{{.Image}}", hostcore.Container).Said()
	if err != nil {
		return nil, fmt.Errorf("couldn't read which image HQ runs: %w", err)
	}
	var drift []string

	source, _ := os.ReadFile(filepath.Join(m.Lib, ".source"))
	if recorded := strings.TrimPrefix(strings.TrimSpace(string(source)), "image "); recorded != running {
		drift = append(drift, fmt.Sprintf("the installed files came from %q, but HQ runs %s", recorded, running))
	}

	stage, err := os.MkdirTemp(m.Runtime, "severino-hq-verify.")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(stage)
	if err := m.extract(ctx, running, stage); err != nil {
		return nil, err
	}
	differs, err := m.treeDrift(ctx, stage)
	if err != nil {
		return nil, err
	}
	drift = append(drift, differs...)

	// What an apply of the release's playbook would change: its units, the
	// drop-ins host.json decides, the tmpfiles rule and the deploy rule.
	changes, err := m.SetupDrift(ctx, m.Lib)
	if err != nil {
		return nil, err
	}
	drift = append(drift, changes...)
	return append(drift, m.runnerRules(ctx)...), nil
}

var (
	unrestricted = regexp.MustCompile(`(?m)(^|[\s:])ALL\s*$`)
	// setsEnvironment is a rule that lets its caller set SUDO_USER, which says
	// who asks for a deploy (approved).
	setsEnvironment = regexp.MustCompile(`(^|[\s:])SETENV:`)
)

// runners is each Actions runner systemd holds on this host, whichever
// repository's, and whom it runs as.
func (m *Machine) runners(ctx context.Context) ([]RunnerConfig, error) {
	units, err := m.Units.Loaded(ctx, runnerUnits)
	if err != nil {
		return nil, fmt.Errorf("couldn't ask systemd about the Actions runner: %w", err)
	}
	var found []RunnerConfig
	for _, name := range units {
		unit, err := m.unit(ctx, name)
		if err != nil {
			return nil, err
		}
		if unit.LoadState == "loaded" {
			found = append(found, RunnerConfig{Unit: name, User: unit.User})
		}
	}
	return found, nil
}

// runner is the Actions runner that deploys to this host: the one host.json
// names, else the one registered to HQ's own repository, by the name GitHub
// gives its unit, and nil on a host with neither. Another repository's runner
// is never taken for it, since the setup lets this one deploy as root.
func (m *Machine) runner(ctx context.Context, config Config) (*RunnerConfig, error) {
	if config.Runner != (RunnerConfig{}) {
		return &config.Runner, nil
	}
	all, err := m.runners(ctx)
	if err != nil {
		return nil, err
	}
	ours := strings.ToLower("actions.runner." + strings.ReplaceAll(BuildSource, "/", "-") + ".")
	all = slices.DeleteFunc(all, func(runner RunnerConfig) bool { return !strings.HasPrefix(strings.ToLower(runner.Unit), ours) })
	switch len(all) {
	case 0:
		return nil, nil
	case 1:
		if err := checkRunner(all[0]); err != nil {
			return nil, fmt.Errorf("the Actions runner %s: %w", all[0].Unit, err)
		}
		return &all[0], nil
	}
	return nil, errors.New("this server has more than one Actions runner for HQ's repository; set runner in host.json to the one that deploys")
}

// runnerRules: the Actions runner runs as its own account, which may run
// through sudo what HQ's one rule names (runnerMayRun) and nothing else. Only root can list another account's rules without a password.
func (m *Machine) runnerRules(ctx context.Context) []string {
	config, err := LoadConfig(m.HostConfig)
	if err != nil {
		return []string{err.Error()}
	}
	runner, err := m.runner(ctx, config)
	if err != nil {
		return []string{err.Error()}
	}
	if runner == nil {
		return nil
	}
	runners, err := m.runners(ctx)
	if err != nil {
		return []string{err.Error()}
	}
	if len(runners) != 1 {
		units := make([]string, len(runners))
		for i, found := range runners {
			units[i] = found.Unit
		}
		return []string{"expected one Actions runner unit, found: " + cmp.Or(strings.Join(units, " "), "none")}
	}
	user := runners[0].User
	if user != runner.User {
		return []string{fmt.Sprintf("the Actions runner runs as '%s'; it must run as the deploy account, '%s'", cmp.Or(user, "root"), runner.User)}
	}
	rules, err := m.Command(ctx, "sudo", "-n", "-l", "-U", user).Said()
	if err != nil {
		return []string{fmt.Sprintf("couldn't list %s's sudo rules: %v", user, err)}
	}
	program := filepath.Join(m.Lib, hostRelative)
	var drift []string
	if unrestricted.MatchString(rules) {
		drift = append(drift, user+" may run any command through sudo")
	} else {
		for _, command := range runnerMayRun(program) {
			if !regexp.MustCompile(`(?m)NOPASSWD:(.*,)?\s*` + regexp.QuoteMeta(command) + `\s*(,|$)`).MatchString(rules) {
				drift = append(drift, fmt.Sprintf("%s has no NOPASSWD sudo rule for %s", user, command))
			}
		}
	}
	if setsEnvironment.MatchString(rules) {
		drift = append(drift, user+" may set its own environment through sudo (SETENV), so it could fake who asked for a deploy")
	}
	return append(drift, onlyRendered(user, rules, program)...)
}

// runnerMayRun is each command the setup's sudo rule lets the runner run as root.
func runnerMayRun(program string) []string {
	return []string{program + " deploy *", program + " rehearse *"}
}

// onlyRendered: every command sudo lists for the runner is one HQ renders a
// rule for. sudo-rs resolves the aliases, groups and includes, and names no
// rule's source, so a failure says how to find it.
func onlyRendered(user, rules, program string) []string {
	commands, found := listedCommands(rules)
	if !found {
		return []string{"couldn't read " + user + "'s sudo rules: sudo listed no commands"}
	}
	var drift []string
	for _, command := range commands {
		if !slices.Contains(runnerMayRun(program), command) {
			drift = append(drift, fmt.Sprintf("%s may run %s through sudo, which HQ didn't set up; 'sudo grep -rn %s /etc/sudoers /etc/sudoers.d' finds the rule", user, command, user))
		}
	}
	return drift
}

var sudoTags = regexp.MustCompile(`^(?:[A-Z_]+:\s*|[A-Z_]+=\S+\s+)*`)

// listedCommands are the commands `sudo -l -U` lists, each with its spacing
// collapsed: an entry is `(runas) TAGS: command, command`, aliases expanded.
func listedCommands(rules string) (commands []string, found bool) {
	_, entries, found := strings.Cut(rules, "may run the following commands")
	if !found {
		return nil, false
	}
	_, entries, _ = strings.Cut(entries, "\n")
	for line := range strings.SplitSeq(entries, "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "(") {
			_, line, _ = strings.Cut(line, ")")
		}
		for command := range strings.SplitSeq(line, ", ") {
			if command = strings.Join(strings.Fields(sudoTags.ReplaceAllString(strings.TrimSpace(command), "")), " "); command != "" {
				commands = append(commands, command)
			}
		}
	}
	return commands, true
}

// treeDrift is each file that is in one of image's tree, copied out to stage,
// and the host's and not in the other, or in both with different bytes, as
// diff names it; diffutils is essential on every host HQ installs on. The
// tree's own provenance files are not the image's and are left out.
func (m *Machine) treeDrift(ctx context.Context, stage string) ([]string, error) {
	differs, err := m.Command(ctx, "diff", "-rq", "--no-dereference", stage, m.Lib).Said()
	// diff exits 1 where the two differ, and above where it could not tell.
	if exited, ok := errors.AsType[*exec.ExitError](err); err == nil || !ok || exited.ExitCode() != 1 {
		return nil, err
	}
	drift := strings.Split(strings.ReplaceAll(differs, stage, "image:/app"), "\n")
	return slices.DeleteFunc(drift, func(line string) bool {
		return line == "Only in "+m.Lib+": .source" || line == "Only in "+m.Lib+": .synced-at"
	}), nil
}
