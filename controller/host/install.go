package host

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Install sets the host up for the release its tree holds, as a deploy does
// once HQ is healthy on it: root's verifier and workerd first, since the
// verifier checks the runner image the tree pins, then that image pulled,
// which applies the host's playbook (Setup).
// If the playbook fails, every unit file is put back as it was.
func (d *Deployer) Install(ctx context.Context) (err error) {
	if err := d.Programs(ctx); err != nil {
		return err
	}
	runner, err := pinnedRunner(d.Lib)
	if err != nil {
		return err
	}
	if err := d.pullVerified(ctx, runner); err != nil {
		return err
	}
	units, err := d.installedUnits()
	if err != nil {
		return err
	}
	if err := d.Setup(ctx, runner, d.Lib); err != nil {
		return errors.Join(err, d.putUnits(units), d.run(context.WithoutCancel(ctx), "systemctl", "daemon-reload"))
	}
	fmt.Fprintln(d.Out, "Severino HQ installed, preflighted, and enabled.")
	return d.probed(ctx)
}

// Configure makes candidate the host's configuration, then installs on it.
// This release reads it first, as visudo reads a sudoers file before it
// replaces the live one: every reader of host.json (each sign-in's signer, a
// controller pass, the web's start) is this release's hq-host until a deploy
// replaces it, so a field only a later release knows is refused here, never
// left in place for each of them to fail on until that release lands.
func (d *Deployer) Configure(ctx context.Context, candidate string) error {
	data, err := os.ReadFile(candidate)
	if err != nil {
		return err
	}
	return d.configure(ctx, data, candidate)
}

// configure is Configure on data, which from names.
func (d *Deployer) configure(ctx context.Context, data []byte, from string) error {
	config, err := ReadConfig(data)
	if err != nil {
		return fmt.Errorf("%s is left as it is: %s: %w; a field this release does not know is written once the release that adds it is deployed", d.HostConfig, from, err)
	}
	runs, unread := LoadConfig(d.HostConfig)
	_, absent := os.Lstat(d.HostConfig)
	if err := d.configured(data); err != nil {
		return err
	}
	if err := d.Install(ctx); err != nil {
		return err
	}
	// The web is told these as it starts, which a first install has just had
	// it do. A signer changed is restarted for by hand, once its key is made.
	told := func(c Config) any { return []any{c.Address, c.Settings} }
	if absent != nil || unread == nil && reflect.DeepEqual(told(runs), told(config)) {
		return nil
	}
	return d.run(ctx, "systemctl", "restart", hostcore.WebUnit)
}

// configured writes data, which this release reads, as host.json: with the
// mode the operator gave the one there, else root's alone.
func (m *Machine) configured(data []byte) error {
	mode := fs.FileMode(0o600)
	if held, err := os.Stat(m.HostConfig); err == nil {
		mode = held.Mode().Perm()
	}
	if err := os.MkdirAll(filepath.Dir(m.HostConfig), 0o755); err != nil {
		return err
	}
	return atomicfile.WriteFile(m.HostConfig, data, mode)
}

// probed waits on each signer's probe, which the setup queued without
// waiting, so an operator's install ends failing, with what the probe said,
// when a signer cannot do its work. A key not yet made is the install's next
// step, which the probe's exit (SignProbeUnprovisioned) says and its status
// names the command of, and fails nothing: a first install comes before
// --provision, which needs the directories it makes. A deploy never waits
// on a probe: hq-host check prints it there.
func (d *Deployer) probed(ctx context.Context) error {
	var errs []error
	for _, caller := range SignCallers {
		unit := SignProbeOf(caller)
		if d.run(ctx, "systemctl", "start", unit) == nil {
			continue
		}
		// Unread, the journal says why.
		state, _ := d.Units.Unit(ctx, unit)
		said := cmp.Or(state.StatusText, "'journalctl -u "+unit+"' says why")
		if state.ExecMainStatus == SignProbeUnprovisioned {
			fmt.Fprintf(d.Out, "Next: %s: %s\n", unit, said)
			continue
		}
		errs = append(errs, fmt.Errorf("%s failed: %s", unit, said))
	}
	return errors.Join(errs...)
}

// Record writes image as the release the web unit runs.
func (m *Machine) Record(image string) error {
	if _, err := Pinned(image); err != nil {
		return err
	}
	if err := os.MkdirAll(m.State, 0o755); err != nil {
		return err
	}
	return atomicfile.WriteFile(m.ReleasePath(), []byte(image+"\n"), 0o644)
}

// unitFiles is every unit file and drop-in of this repository's in the
// systemd directory, by its path there.
type unitFiles map[string][]byte

// putUnits puts the systemd directory back as saved: each saved file
// restored, each one added since removed.
func (m *Machine) putUnits(saved unitFiles) error {
	now, err := m.installedUnits()
	if err != nil {
		return err
	}
	var errs []error
	for name := range now {
		if _, kept := saved[name]; !kept {
			errs = append(errs, os.Remove(filepath.Join(m.Systemd, name)))
		}
	}
	for name, data := range saved {
		target := filepath.Join(m.Systemd, name)
		errs = append(errs, os.MkdirAll(filepath.Dir(target), 0o755), atomicfile.WriteFile(target, data, 0o644))
	}
	return errors.Join(errs...)
}

// installedUnits reads every severino-hq unit and drop-in installed.
func (m *Machine) installedUnits() (unitFiles, error) {
	units := unitFiles{}
	shipped, err := Shipped(m.Systemd)
	if err != nil {
		return nil, err
	}
	for _, name := range shipped {
		if !strings.HasPrefix(name, "severino-hq") {
			continue
		}
		if units[name], err = os.ReadFile(filepath.Join(m.Systemd, name)); err != nil {
			return nil, err
		}
	}
	return units, nil
}
