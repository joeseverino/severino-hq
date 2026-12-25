package host

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Units is what this host's systemd says of its units (package systemd).
type Units interface {
	// Unit is a unit by name, loaded as systemd is asked; one the host does
	// not have is stated as not-found.
	Unit(ctx context.Context, name string) (Unit, error)
	// Loaded is the name of each unit systemd holds whose name the glob matches.
	Loaded(ctx context.Context, glob string) ([]string, error)
}

// Unit is a unit's properties, in systemd's own types and named as its bus
// names them (org.freedesktop.systemd1(5)); one its type does not have is
// zero, as is an instant systemd has not recorded.
type Unit struct {
	ID, Description                    string
	LoadState, ActiveState, SubState   string
	UnitFileState, Result, StatusText  string
	FragmentPath, User                 string
	Requires, RequiresMountsFor        []string
	ConditionResult                    bool
	ExecMainCode, ExecMainStatus       int
	NRestarts                          int
	ExecStartPre, ExecStart            [][]string
	InactiveExit, InactiveEnter        time.Time
	ActiveEnter, Condition             time.Time
	ExecMainStart, ExecMainExit        time.Time
	LastTrigger, NextElapse            time.Time
	ActiveEnterSinceBoot, NextInUptime time.Duration
	// Activates is the unit a timer or a path starts (Unit).
	Activates string
}

// up is whether the unit is active, as systemctl is-active counts it
// (systemctl-is-active.c).
func (u Unit) up() bool {
	return slices.Contains([]string{"active", "reloading", "refreshing"}, u.ActiveState)
}

// operators is whether the machine's operator put the unit's file there: it is
// loaded, from the directory systemd.unit(5) keeps for the administrator's
// own units. FragmentPath is the file systemd settled on, so each way a name
// can stand in that directory reads as whose file it is:
//   - an instance reads as its template's file;
//   - a link to a file outside systemd's load path (systemctl link) reads as
//     the link, the operator's;
//   - an alias of a package's unit reads as the package's file, and so does a
//     package's unit with a drop-in, whose program is still the package's;
//   - a mask reads as the link that masks it, but is not loaded.
func (u Unit) operators() bool {
	return u.LoadState == "loaded" && filepath.Dir(u.FragmentPath) == SystemdDir
}

var (
	unitRecorded    = api.MustPattern("HostUnitRecord", "properties", "unit")
	unitWord        = api.MustPattern("HostUnitRecord", "properties", "active")
	unitTitle       = api.MustAdmit("HostUnitRecord", "properties", "title")
	unitSaid        = api.MustAdmit("HostUnitRecord", "properties", "status")
	unitRequirement = api.MustLimit("HostUnitRecord", "properties", "requires", "maxItems")
)

// units is one record per shipped unit, then one per loaded service outside
// that set which systemd restarted on its own or holds as failed: a unit HQ
// does not ship can loop for days, or a oneshot stay failed, with nothing
// else watching it. NRestarts counts systemd's own restarts since the unit was
// last started deliberately; a oneshot that failed was never restarted, so
// only its state says so.
func (c *Controller) units(ctx context.Context) ([]runtime.HostUnitRecord, error) {
	shipped, err := Shipped(c.UnitDir())
	if err != nil {
		return nil, err
	}
	reported, err := Reported(c.UnitDir(), shipped)
	if err != nil {
		return nil, err
	}
	readAt := c.Now().UTC().Format(time.RFC3339)
	records, seen := []runtime.HostUnitRecord{}, map[string]bool{}
	for _, name := range reported {
		unit, err := c.Units.Unit(ctx, name)
		if err != nil {
			return nil, fmt.Errorf("systemd could not be asked for %s: %w", name, err)
		}
		record, ok := unitRecord(unit, readAt)
		if !ok || seen[record.Unit] {
			return nil, errors.New("systemd's answer for " + name + " is not a unit's state")
		}
		seen[record.Unit] = true
		records = append(records, record)
	}
	loaded, err := c.Units.Loaded(ctx, "*.service")
	if err != nil {
		return nil, fmt.Errorf("systemd could not be asked which services restart or failed: %w", err)
	}
	slices.Sort(loaded)
	for _, name := range loaded {
		if seen[name] || !IsUnit(name) {
			continue
		}
		unit, err := c.Units.Unit(ctx, name)
		if err != nil {
			return nil, fmt.Errorf("systemd could not be asked which services restart or failed: %w", err)
		}
		if unit.NRestarts == 0 && unit.ActiveState != "failed" {
			continue
		}
		// Its names and words are not HQ's, so one the contract does
		// not admit is passed over, never a refusal of the units HQ ships.
		record, ok := unitRecord(unit, readAt)
		if !ok || seen[record.Unit] {
			continue
		}
		seen[record.Unit] = true
		record.Foreign = true
		// A status is shown on pages, in the API and to agents. The operator
		// who wrote the unit chose the program that speaks for it and reads
		// what it says there; what a package's program puts in its own (a
		// client's address, a file it serves) nobody here chose to show.
		if !unit.operators() {
			record.Status = ""
		}
		records = append(records, record)
	}
	return records, nil
}

// unitRecord is the record of a unit, or false for one whose name or states
// the contract does not admit. It holds no command line and no environment. A
// title or a status the contract does not admit is left out, never cut: HQ
// falls back to the unit's name.
func unitRecord(unit Unit, readAt string) (runtime.HostUnitRecord, bool) {
	record := runtime.HostUnitRecord{
		Unit: unit.ID, Load: unit.LoadState, FileState: unit.UnitFileState,
		Active: unit.ActiveState, Sub: unit.SubState, Result: unit.Result,
		MainCode: unit.ExecMainCode, MainStatus: unit.ExecMainStatus, Restarts: unit.NRestarts,
		Condition: "no", Activates: unit.Activates, Requires: requirements(unit),
		StartedAt: instant(unit.InactiveExit), EndedAt: instant(unit.InactiveEnter),
		ActiveAt: instant(unit.ActiveEnter), ConditionAt: instant(unit.Condition),
		LastTriggerAt: instant(unit.LastTrigger), NextElapseAt: instant(nextElapse(unit)), ReadAt: readAt,
	}
	if unit.ConditionResult {
		record.Condition = "yes"
	}
	if unitTitle(unit.Description) {
		record.Title = unit.Description
	}
	if unitSaid(unit.StatusText) {
		record.Status = unit.StatusText
	}
	for _, stated := range []string{record.Load, record.Active, record.Sub} {
		if !unitWord.MatchString(stated) {
			return record, false
		}
	}
	for _, word := range []string{record.FileState, record.Result} {
		if word != "" && !unitWord.MatchString(word) {
			return record, false
		}
	}
	return record, unitRecorded.MatchString(record.Unit) && (record.Activates == "" || unitRecorded.MatchString(record.Activates))
}

func instant(at time.Time) string {
	if at.IsZero() {
		return ""
	}
	return at.UTC().Format(time.RFC3339)
}

// nextElapse is when a timer next elapses, on the wall clock. Where its
// schedule counts from a boot or a run (OnBootSec, OnUnitInactiveSec) systemd
// gives that only on the monotonic clock: it is placed by the instant the
// timer last went active, which systemd gives on both. Where it also has a
// calendar schedule, it elapses at the earlier of the two.
func nextElapse(unit Unit) time.Time {
	if unit.NextInUptime == 0 || unit.ActiveEnterSinceBoot == 0 || unit.ActiveEnter.IsZero() {
		return unit.NextElapse
	}
	at := unit.ActiveEnter.Add(unit.NextInUptime - unit.ActiveEnterSinceBoot)
	if !unit.NextElapse.IsZero() && unit.NextElapse.Before(at) {
		return unit.NextElapse
	}
	return at
}

// requirements is the units a unit cannot start without, each once: those it
// requires, and the mount unit of each path it needs mounted, which systemd
// leaves out of Requires when the host has no such mount. One the contract
// does not admit, or past its count, is left out.
func requirements(unit Unit) []string {
	required := []string{}
	for _, name := range append(slices.Clone(unit.Requires), mountUnits(unit.RequiresMountsFor)...) {
		if len(required) < unitRequirement && unitRecorded.MatchString(name) && !slices.Contains(required, name) {
			required = append(required, name)
		}
	}
	return required
}

// mountUnits is the mount unit systemd names for each path, as systemd-escape
// --path --suffix=mount names it, so the reading keeps the unit and never the
// path.
func mountUnits(paths []string) []string {
	units := []string{}
	for _, path := range paths {
		if !strings.HasPrefix(path, "/") {
			continue
		}
		trimmed := strings.Trim(filepath.Clean(path), "/")
		if trimmed == "" {
			units = append(units, "-.mount")
			continue
		}
		var name strings.Builder
		for i := range len(trimmed) {
			switch c := trimmed[i]; {
			case c == '/':
				name.WriteByte('-')
			case (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == ':' || c == '_' || (c == '.' && i > 0):
				name.WriteByte(c)
			default:
				fmt.Fprintf(&name, `\x%02x`, c)
			}
		}
		units = append(units, name.String()+".mount")
	}
	return units
}
