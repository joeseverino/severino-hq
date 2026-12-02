package host

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strings"
)

// unitSuffixes are the unit types systemd reads from a unit directory: every
// type of unit HQ ships, and of a service it reads beside them (Foreign). A
// scope, which systemd makes for a login, a container or a snap and forgets
// when it ends, is none of them.
var unitSuffixes = []string{".service", ".socket", ".mount", ".automount", ".swap", ".target", ".path", ".timer", ".slice"}

// IsUnit is whether name is of a type systemd reads from a unit directory,
// so of a unit the machine's reading of its units can hold.
func IsUnit(name string) bool {
	return slices.ContainsFunc(unitSuffixes, func(suffix string) bool { return strings.HasSuffix(name, suffix) })
}

// Shipped is every file under dir that systemd would read, relative to dir and
// sorted: a unit at the top level, or a .conf drop-in one directory down.
// That is systemd's rule, so a unit added to the repository is in the set
// with nothing here changing. Templates (*.example) are a person's to copy.
func Shipped(dir string) ([]string, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, fmt.Errorf("no unit directory at %s", dir)
	}
	var shipped []string
	for _, entry := range entries {
		name := entry.Name()
		switch {
		case entry.Type().IsRegular() && IsUnit(name):
			shipped = append(shipped, name)
		case entry.IsDir() && strings.HasSuffix(name, ".d"):
			dropins, err := os.ReadDir(filepath.Join(dir, name))
			if err != nil {
				return nil, err
			}
			for _, dropin := range dropins {
				if dropin.Type().IsRegular() && strings.HasSuffix(dropin.Name(), ".conf") {
					shipped = append(shipped, path.Join(name, dropin.Name()))
				}
			}
		}
	}
	slices.Sort(shipped)
	return shipped, nil
}

// Verified is the path of every unit under dir that `systemd-analyze verify`
// is given, by the setup before it installs a unit and by CI's lint:units
// alike: the whole set loads together, so an ordering cycle between two of
// them is found. Each unit's drop-ins load with it.
func Verified(dir string, shipped []string) []string {
	var units []string
	for _, name := range shipped {
		if !strings.Contains(name, "/") {
			units = append(units, filepath.Join(dir, name))
		}
	}
	return units
}

// passStarters is each shipped timer and path unit under dir that starts a
// controller pass: the unit its Unit= names, or else the service of its own
// name, as systemd reads it (systemd.timer(5), systemd.path(5)).
func passStarters(dir string) ([]string, error) {
	shipped, err := Shipped(dir)
	if err != nil {
		return nil, err
	}
	var starters []string
	for _, name := range shipped {
		base, found := strings.CutSuffix(name, ".timer")
		if !found {
			base, found = strings.CutSuffix(name, ".path")
		}
		if !found || strings.Contains(name, "/") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			return nil, err
		}
		started := base + ".service"
		for line := range strings.Lines(string(data)) {
			if value, ok := strings.CutPrefix(strings.TrimSpace(line), "Unit="); ok {
				started = strings.TrimSpace(value)
			}
		}
		if started == ControllerUnit {
			starters = append(starters, name)
		}
	}
	return starters, nil
}

// start starts each of names, those that start a controller pass under the
// unit directory units last: a pass reads the state of every unit HQ ships,
// so one that began while the rest were still stopped would report them so.
func (m *Machine) start(ctx context.Context, units string, names []string) error {
	starters, err := passStarters(units)
	if err != nil {
		return err
	}
	var errs []error
	for _, last := range []bool{false, true} {
		for _, name := range names {
			if slices.Contains(starters, name) == last {
				errs = append(errs, m.run(ctx, "systemctl", "start", name))
			}
		}
	}
	return errors.Join(errs...)
}
