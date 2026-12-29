package host

import (
	"context"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Machine is where an install or a deploy acts, and how it runs a command
// there. Every path is a field so a test can relocate the whole host.
type Machine struct {
	// Lib is the root-owned tree root's units execute from.
	Lib string
	// Systemd and Tmpfiles are where units and tmpfiles rules are installed.
	Systemd, Tmpfiles string
	// LogDir holds each step's full output, readable by root alone: the
	// deploy's own output is a public Actions log.
	LogDir string
	// State holds the release record.
	State string
	// Seal holds the controller's sealing keys (SealDir on a host), and
	// SealPublic the public half the web seals with (SealPublicKey).
	Seal, SealPublic string
	// ACME is the controller's certificate state (ACMEDir on a host).
	ACME string
	// SecretKey is HQ's signing key (SecretKeyFile on a host), and AppEnv the
	// application environment the renderer wrote.
	SecretKey, AppEnv string
	// KeptDir holds the connections of a host that keeps them itself
	// (project.KeptDir on a host).
	KeptDir string
	// Roots is what this host trusts a server's certificate by (HostRoots).
	Roots string
	// Runtime is /run, where the deploy stages what it must not leave behind.
	Runtime string
	// Backups holds the backup archives (BackupDir on a host); the newest is
	// lent to an applying pass for its off-site copy.
	Backups string
	// Runs registers each run that starts containers (RunsDir on a host).
	Runs string
	// Sudoers is where the runner's sudo rule is installed.
	Sudoers string
	// HostConfig is the host's own configuration (Config).
	HostConfig string
	// Programs installs the programs the host runs from outside the tree,
	// each at its pinned release: the signature verifier a deploy uses, and
	// the runtime of the events Worker on this host. One already in place at
	// its pin is left as it is, so every setup runs it.
	Programs func(ctx context.Context) error
	// Units is this host's systemd (package systemd).
	Units Units
	// Command builds a command; a test substitutes its own.
	Command func(ctx context.Context, name string, args ...string) *hostcore.Cmd
	// Own makes a path in the tree root's; a test, run unprivileged, does not.
	Own func(path string) error
	// Owner gives name, beneath root, to the controller's account. Every path
	// is resolved beneath root, so a link cannot carry a change outside it.
	Owner func(root *os.Root, name string) error
	// Lend gives a backup archive's group to the controller's account, which
	// reads it once a pass is lent it; a test, run unprivileged, does not.
	Lend func(path string) error
	// Out is the public log: one line per step, nothing a host is made of.
	Out io.Writer
}

// UnitDir is the shipped unit directory in the tree.
func (m *Machine) UnitDir() string { return filepath.Join(m.Lib, "deploy", "systemd") }

// ReleasePath is the release record's path.
func (m *Machine) ReleasePath() string { return filepath.Join(m.State, "release") }

// RehearsalPagesPath is root's copy of what each page cost in the walk of the
// last rehearsal, and of the running release's, on a copy of production's data, keyed by the release's
// revision inside it.
func (m *Machine) RehearsalPagesPath() string { return filepath.Join(m.State, "rehearsal-pages.json") }

// run runs a command whose words when it fails are safe for the public log:
// systemctl and docker verbs that print nothing of the host's.
func (m *Machine) run(ctx context.Context, name string, args ...string) error {
	return m.feed(ctx, nil, name, args...)
}

// feed is run with input on the command's standard input.
func (m *Machine) feed(ctx context.Context, input []byte, name string, args ...string) error {
	command := m.Command(ctx, name, args...)
	hostcore.Feed(command.Cmd, input)
	if _, err := command.Said(); err != nil {
		return fmt.Errorf("%s %v: %w", name, args, err)
	}
	return nil
}

// inspect is what docker shows of the image, network or volume (kind) name, as
// format has it, or an error where docker shows none.
func (m *Machine) inspect(ctx context.Context, kind, format, name string) (string, error) {
	shown, err := m.Command(ctx, "docker", kind, "inspect", "--format", format, name).Said()
	if err != nil {
		return "", fmt.Errorf("docker shows no %s %s: %w", kind, name, err)
	}
	return shown, nil
}

// privateLog is LogDir/name.log, root's alone, which takes that name once it
// is written whole.
func (m *Machine) privateLog(name string) (*atomicfile.File, error) {
	if err := os.MkdirAll(m.LogDir, 0o700); err != nil {
		return nil, err
	}
	return atomicfile.Create(filepath.Join(m.LogDir, name+".log"), 0o600)
}

// private runs a command with its output in LogDir/log.log and only whether
// it passed in the public log.
func (m *Machine) private(ctx context.Context, label, log, name string, args ...string) error {
	file, err := m.privateLog(log)
	if err != nil {
		return err
	}
	defer file.Discard()
	command := m.Command(ctx, name, args...)
	command.Stdout, command.Stderr = file.File, file.File
	runErr := command.Run()
	if err := file.Replace(); err != nil {
		return err
	}
	if runErr != nil {
		fmt.Fprintf(m.Out, "%s failed; 'sudo less %s' says why.\n", label, filepath.Join(m.LogDir, log+".log"))
		return fmt.Errorf("%s failed: %w", label, runErr)
	}
	fmt.Fprintf(m.Out, "%s passed.\n", label)
	return nil
}

// unit is what systemd states of the unit name now.
func (m *Machine) unit(ctx context.Context, name string) (Unit, error) {
	state, err := m.Units.Unit(ctx, name)
	if err != nil {
		return state, fmt.Errorf("systemd could not be asked for %s: %w", name, err)
	}
	return state, nil
}
