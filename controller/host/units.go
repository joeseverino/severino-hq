package host

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
)

// unitSuffixes are the unit types systemd reads from a unit directory: every
// type of unit HQ ships, and of a service it reads beside them (Foreign). A
// scope, which systemd makes for a login, a container or a snap and forgets
// when it ends, is none of them.
var unitSuffixes = []string{".service", ".socket", ".mount", ".automount", ".swap", ".target", ".path", ".timer", ".slice"}

// connection is the instance systemd starts for one connection an Accept=yes
// socket accepted: the socket's accept count, from systemd 258 its cookie,
// then the peer in its address family's shape (socket.c's
// instance_from_socket): AF_UNIX's pid, pidfd id and uid, or unknown, and an
// address and port on each side for AF_INET, AF_INET6 and AF_VSOCK.
var connection = regexp.MustCompile(`@[0-9]+-([0-9]+-)?(unknown|[0-9]+(_[0-9]+)?-[0-9]+|[0-9a-f:.]+:[0-9]+-[0-9a-f:.]+:[0-9]+)\.service$`)

// IsUnit is whether name is of a unit the machine's reading of its units can
// hold: of a type systemd reads from a unit directory, and never a
// connection's instance, which systemd unloads when its connection ends and
// whose failure is that one connection's.
func IsUnit(name string) bool {
	return slices.ContainsFunc(unitSuffixes, func(suffix string) bool { return strings.HasSuffix(name, suffix) }) &&
		!connection.MatchString(name)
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
// them is found. Each unit's drop-ins load with it. A template a shipped unit
// names an instance of is verified as those instances, which verify finds by
// their template (systemd-analyze(1)), so each %i is the one systemd runs.
func Verified(dir string, shipped []string) ([]string, error) {
	reported, err := Reported(dir, shipped)
	if err != nil {
		return nil, err
	}
	var units []string
	for _, name := range shipped {
		if strings.Contains(name, "/") {
			continue
		}
		instances := slices.DeleteFunc(slices.Clone(reported), func(unit string) bool { return template(unit) != name })
		if len(instances) == 0 {
			instances = []string{name}
		}
		for _, unit := range instances {
			units = append(units, filepath.Join(dir, unit))
		}
	}
	return units, nil
}

// passStarters is each shipped timer and path unit under dir, an instance of
// a template among them, that starts a controller pass: the unit its Unit=
// names, its instance for %i, or else the service of its own name, as
// systemd reads it (systemd.timer(5), systemd.path(5)).
func passStarters(dir string) ([]string, error) {
	shipped, err := Shipped(dir)
	if err != nil {
		return nil, err
	}
	reported, err := Reported(dir, shipped)
	if err != nil {
		return nil, err
	}
	var starters []string
	for _, name := range reported {
		base, found := strings.CutSuffix(name, ".timer")
		if !found {
			base, found = strings.CutSuffix(name, ".path")
		}
		if !found {
			continue
		}
		file, argument := name, ""
		if instance(name) {
			file = template(name)
			_, argument, _ = strings.Cut(base, "@")
		}
		data, err := os.ReadFile(filepath.Join(dir, file))
		if err != nil {
			return nil, err
		}
		started := base + ".service"
		for line := range strings.Lines(string(data)) {
			if value, ok := strings.CutPrefix(strings.TrimSpace(line), "Unit="); ok {
				started = strings.ReplaceAll(strings.TrimSpace(value), "%i", argument)
			}
		}
		if started == ControllerUnit {
			starters = append(starters, name)
		}
	}
	return starters, nil
}

// runOnce is each service or service instance of names whose unit and
// drop-ins under dir make it a oneshot that does not remain after it exits
// (systemd.service(5)): it ends once it has run and reads inactive again, so
// the setup runs it and never counts it among what it keeps running.
func runOnce(dir string, shipped, names []string) ([]string, error) {
	var once []string
	for _, name := range names {
		if !strings.HasSuffix(name, ".service") || strings.Contains(name, "@.") {
			continue
		}
		file := name
		if instance(name) {
			file = template(name)
		}
		kind, remains := "", false
		for _, part := range append([]string{file}, dropInsOf(name, shipped)...) {
			assignments, err := sectionAssignments(filepath.Join(dir, part), "[Service]")
			if err != nil {
				return nil, err
			}
			for _, assignment := range assignments {
				key, value, _ := strings.Cut(assignment, "=")
				switch key {
				case "Type":
					kind = value
				case "RemainAfterExit":
					remains = systemdTrue(value)
				}
			}
		}
		if kind == "oneshot" && !remains {
			once = append(once, name)
		}
	}
	return once, nil
}

// systemdTrue is whether value is one of systemd's words for true
// (systemd.syntax(7)).
func systemdTrue(value string) bool {
	return slices.Contains([]string{"1", "yes", "y", "true", "t", "on"}, strings.ToLower(value))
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
