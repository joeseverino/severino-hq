package host

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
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
	if _, err := ReadConfig(data); err != nil {
		return fmt.Errorf("%s is left as it is: %s: %w; a field this release does not know is written once the release that adds it is deployed", d.HostConfig, candidate, err)
	}
	// The mode the operator gave it, else root's alone.
	mode := fs.FileMode(0o600)
	if held, err := os.Stat(d.HostConfig); err == nil {
		mode = held.Mode().Perm()
	}
	if err := os.MkdirAll(filepath.Dir(d.HostConfig), 0o755); err != nil {
		return err
	}
	if err := atomicfile.WriteFile(d.HostConfig, data, mode); err != nil {
		return err
	}
	return d.Install(ctx)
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
		shown, _ := d.Command(ctx, "systemctl", "show", "--property=ExecMainStatus,StatusText", "--", unit).Output()
		value := map[string]string{}
		for line := range strings.SplitSeq(string(shown), "\n") {
			if key, v, ok := strings.Cut(line, "="); ok {
				value[key] = strings.TrimSpace(v)
			}
		}
		said := value["StatusText"]
		if said == "" {
			said = "'journalctl -u " + unit + "' says why"
		}
		if value["ExecMainStatus"] == strconv.Itoa(SignProbeUnprovisioned) {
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
	entries, err := os.ReadDir(m.Systemd)
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		name := entry.Name()
		if !strings.HasPrefix(name, "severino-hq") {
			continue
		}
		if entry.Type().IsRegular() {
			data, err := os.ReadFile(filepath.Join(m.Systemd, name))
			if err != nil {
				return nil, err
			}
			units[name] = data
			continue
		}
		if !entry.IsDir() {
			continue
		}
		dropins, err := os.ReadDir(filepath.Join(m.Systemd, name))
		if err != nil {
			return nil, err
		}
		for _, dropin := range dropins {
			if dropin.Type().IsRegular() {
				data, err := os.ReadFile(filepath.Join(m.Systemd, name, dropin.Name()))
				if err != nil {
					return nil, err
				}
				units[filepath.Join(name, dropin.Name())] = data
			}
		}
	}
	return units, nil
}
