package host

import (
	"bytes"
	"cmp"
	"context"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io/fs"
	"os"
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
		return nil, fmt.Errorf("could not read the image HQ runs: %w", err)
	}
	var drift []string

	source, _ := os.ReadFile(filepath.Join(m.Lib, ".source"))
	if recorded := strings.TrimPrefix(strings.TrimSpace(string(source)), "image "); recorded != running {
		drift = append(drift, fmt.Sprintf("the tree came from %q; HQ runs %s", recorded, running))
	}

	stage, err := os.MkdirTemp(m.Runtime, "severino-hq-verify.")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(stage)
	if err := m.extract(ctx, running, stage); err != nil {
		return nil, err
	}
	differs, err := compareTrees(stage, m.Lib)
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

// runnerRules: the Actions runner runs as its own account, which may run
// through sudo what HQ's one rule names (runnerMayRun) and nothing else. Only root can list another account's rules without a password.
func (m *Machine) runnerRules(ctx context.Context) []string {
	units, err := m.Units.Loaded(ctx, "actions.runner.*.service")
	if err != nil {
		return []string{"could not ask systemd for the Actions runner's unit: " + err.Error()}
	}
	if len(units) != 1 {
		return []string{"expected one Actions runner unit, found: " + cmp.Or(strings.Join(units, " "), "none")}
	}
	unit, err := m.Units.Unit(ctx, units[0])
	if err != nil {
		return []string{"could not ask systemd whom the Actions runner runs as: " + err.Error()}
	}
	user := unit.User
	if user == "" || user == "root" {
		return []string{fmt.Sprintf("the Actions runner runs as '%s'; it must run as the deploy account", cmp.Or(user, "root"))}
	}
	rules, err := m.Command(ctx, "sudo", "-n", "-l", "-U", user).Said()
	if err != nil {
		return []string{fmt.Sprintf("could not list %s's sudo rules: %v", user, err)}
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
		drift = append(drift, user+" may set its own environment through sudo (SETENV), and with it who asks for a deploy")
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
		return []string{"sudo's listing of " + user + "'s rules has no list of commands"}
	}
	var drift []string
	for _, command := range commands {
		if !slices.Contains(runnerMayRun(program), command) {
			drift = append(drift, fmt.Sprintf("%s may run %s through sudo, which HQ does not render; 'sudo grep -rn %s /etc/sudoers /etc/sudoers.d' finds the rule", user, command, user))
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

// compareTrees names every file that is in one tree and not the other, or
// in both with different bytes. The tree's own provenance files are not the
// image's and are not compared.
func compareTrees(want, have string) ([]string, error) {
	wanted, err := files(want)
	if err != nil {
		return nil, err
	}
	had, err := files(have)
	if err != nil {
		return nil, err
	}
	var drift []string
	for name, data := range wanted {
		switch held, ok := had[name]; {
		case !ok:
			drift = append(drift, name+" is missing from the tree")
		case !bytes.Equal(data, held):
			drift = append(drift, name+" differs from the image's")
		}
	}
	for name := range had {
		if _, ok := wanted[name]; !ok && name != ".source" && name != ".synced-at" {
			drift = append(drift, name+" is not the image's")
		}
	}
	slices.Sort(drift)
	return drift, nil
}

// files is every file under dir by its name there, each read beneath dir.
func files(dir string) (map[string][]byte, error) {
	tree, err := os.OpenRoot(dir)
	if err != nil {
		return nil, err
	}
	defer tree.Close()
	found := map[string][]byte{}
	err = fs.WalkDir(tree.FS(), ".", func(name string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		data, err := tree.ReadFile(name)
		if err != nil {
			return err
		}
		found[name] = data
		return nil
	})
	return found, err
}
