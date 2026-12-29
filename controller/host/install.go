package host

import (
	"bytes"
	"cmp"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Install sets the host up for the release its tree holds, as a deploy does
// once HQ is healthy on it: root's verifier first, since it checks the runner
// image the tree pins, then that image pulled, which applies the host's
// playbook (Setup).
// It ends with HQ serving on what host.json says. If it fails, every unit file
// is put back as it was.
func (d *Deployer) Install(ctx context.Context) error { return d.install(ctx, nil) }

// install is Install with config, where there is one, written as host.json
// first. One that fails puts back the host.json it found too, and sets the host
// up on it. What needs the network comes before anything is written.
func (d *Deployer) install(ctx context.Context, config []byte) error {
	if err := d.Verifier(ctx); err != nil {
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
	found, absent := os.ReadFile(d.HostConfig)
	if absent != nil && !errors.Is(absent, fs.ErrNotExist) {
		return absent
	}
	written := found
	if config != nil {
		written = config
	}
	if next, err := ReadConfig(written); err == nil {
		if err := d.signsIn(ctx, next); err != nil {
			return err
		}
	}
	if config != nil {
		if err := d.configured(config); err != nil {
			return err
		}
	}
	apply := func(ctx context.Context, log string) error {
		if err := d.Setup(ctx, runner, d.Lib, log); err != nil {
			return err
		}
		return d.serveConfigured(ctx)
	}
	if err := apply(ctx, SetupLog); err != nil {
		// What cancelled the install does not cancel this.
		ctx := context.WithoutCancel(ctx)
		err = errors.Join(err, d.putUnits(units), d.run(ctx, "systemctl", "daemon-reload"))
		switch {
		case config == nil || bytes.Equal(config, found):
		case absent != nil:
			err = errors.Join(err, os.Remove(d.HostConfig))
		default:
			fmt.Fprintf(d.Out, "Putting %s back as it was, and HQ on it.\n", d.HostConfig)
			err = errors.Join(err, d.configured(found), apply(ctx, putBackLog))
		}
		return err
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
	config, err := ReadConfig(data)
	if err != nil {
		return fmt.Errorf("%s is left as it is: %s: %w; a field this release does not know is written once the release that adds it is deployed", d.HostConfig, candidate, err)
	}
	if err := d.unclaimed(config); err != nil {
		return err
	}
	if err := d.admitsStill(config); err != nil {
		return err
	}
	return d.install(ctx, data)
}

// unclaimed refuses a config that names a setting its 1Password item gives HQ
// already, as the renderer refuses the two together. The item is known as it
// was last rendered, so one this host has not read yet is the renderer's to
// refuse.
func (d *Deployer) unclaimed(config Config) error {
	runs, err := LoadConfig(d.HostConfig)
	if err != nil || config.EnvItem == "" || runs.Vault != config.Vault || runs.EnvItem != config.EnvItem {
		return nil //nolint:nilerr // a host.json that does not read says no item
	}
	held, err := renderedEnv(d.AppEnv)
	if err != nil {
		return err
	}
	for _, name := range config.Settings.names() {
		if _, claimed := held[name]; claimed {
			return fmt.Errorf("nothing was changed: %s is set on the 1Password item %q, and HQ takes a setting from one place: change it there, or remove it there, run 'sudo systemctl start %s' and then this again", name, config.EnvItem, SecretsUnit)
		}
	}
	return nil
}

// serveConfigured restarts HQ unless it is healthy on the address and settings
// host.json names, which it is told as it starts. A restart returns once HQ
// serves, or fails. A signer changed is restarted for by hand, once its key is
// made.
func (d *Deployer) serveConfigured(ctx context.Context) error {
	config, err := LoadConfig(d.HostConfig)
	if err != nil {
		return err
	}
	if web, err := startedOn(ctx, d.Command); err == nil && web.configured(config) && d.healthy(ctx) {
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
	if err := errors.Join(errs...); err != nil {
		return fmt.Errorf("HQ is set up and serves, and a signer cannot do its work: %w", err)
	}
	return nil
}

// Record writes image as the release the web unit runs. One recorded already
// keeps the time it was recorded at (beforeRelease).
func (m *Machine) Record(image string) error {
	if _, err := Pinned(image); err != nil {
		return err
	}
	line := []byte(image + "\n")
	if now, err := os.ReadFile(m.ReleasePath()); err == nil && bytes.Equal(now, line) {
		return nil
	}
	if err := os.MkdirAll(m.State, 0o755); err != nil {
		return err
	}
	return atomicfile.WriteFile(m.ReleasePath(), line, 0o644)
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
