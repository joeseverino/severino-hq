package host

import (
	"cmp"
	"context"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// statedUnits is a systemd that states these units, and any other as one the
// host does not have.
type statedUnits map[string]Unit

func (s statedUnits) Unit(_ context.Context, name string) (Unit, error) {
	unit, held := s[name]
	if !held {
		unit = Unit{LoadState: "not-found", ActiveState: "inactive", SubState: "dead", Result: "success"}
	}
	unit.ID = cmp.Or(unit.ID, name)
	return unit, nil
}

func (s statedUnits) Loaded(_ context.Context, glob string) ([]string, error) {
	var loaded []string
	for name := range maps.Keys(s) {
		if matched, _ := filepath.Match(glob, name); matched {
			loaded = append(loaded, name)
		}
	}
	return loaded, nil
}

// muteUnits is a systemd that does not answer, whatever is asked, or which
// services it holds alone.
type muteUnits struct {
	statedUnits
	all bool
}

func (m muteUnits) Unit(ctx context.Context, name string) (Unit, error) {
	if m.all {
		return Unit{}, errors.New("no bus")
	}
	return m.statedUnits.Unit(ctx, name)
}

func (muteUnits) Loaded(context.Context, string) ([]string, error) { return nil, errors.New("no bus") }

func at(minute, second int) time.Time { return time.Date(2026, 1, 2, 3, minute, second, 0, time.UTC) }

// unitsRead is the reading of a release that ships shipped, on a host whose
// systemd is units.
func unitsRead(t *testing.T, units Units, shipped ...string) ([]runtime.HostUnitRecord, error) {
	t.Helper()
	l := newLaunch(t)
	l.controller.Units = units
	l.controller.Now = func() time.Time { return at(0, 0) }
	if err := errors.Join(os.RemoveAll(l.controller.UnitDir()), os.MkdirAll(l.controller.UnitDir(), 0o755)); err != nil {
		t.Fatal(err)
	}
	for _, name := range shipped {
		put(t, filepath.Join(l.controller.UnitDir(), name), "")
	}
	return l.controller.units(t.Context())
}

func TestEachShippedUnitIsWhatSystemdStatesOfIt(t *testing.T) {
	failed := Unit{
		Description: "Create and verify a Severino HQ backup", LoadState: "loaded", UnitFileState: "static",
		ActiveState: "failed", SubState: "failed", Result: "exit-code", ExecMainCode: 1, ExecMainStatus: 3,
		InactiveExit: at(5, 0), InactiveEnter: at(6, 0), ConditionResult: true, Condition: at(5, 0),
		Requires:          []string{"severino-hq-secrets.service", "sysinit.target"},
		RequiresMountsFor: []string{"/var/lib/severino-hq/automation/", "/", "/srv/example disk"},
		StatusText:        "the backup's volume example-data is not there: hq-host deploy makes it",
		ExecStart:         [][]string{{"/usr/bin/example", "sentinel-value"}},
	}
	timer := Unit{
		LoadState: "loaded", UnitFileState: "enabled", ActiveState: "active", SubState: "waiting", Result: "success",
		LastTrigger: at(5, 0), NextElapse: at(9, 0), Activates: "example.service",
	}

	records, err := unitsRead(t, statedUnits{"example.service": failed, "example.timer": timer}, "example.service", "example.timer", "gone.service")

	const readAt = "2026-01-02T03:00:00Z"
	want := []runtime.HostUnitRecord{{
		Unit: "example.service", Title: failed.Description, Load: "loaded", FileState: "static", Active: "failed", Sub: "failed",
		Result: "exit-code", MainCode: 1, MainStatus: 3, StartedAt: "2026-01-02T03:05:00Z", EndedAt: "2026-01-02T03:06:00Z",
		Condition: "yes", ConditionAt: "2026-01-02T03:05:00Z", ReadAt: readAt, Status: failed.StatusText,
		// A path it needs mounted is kept as that mount's unit.
		Requires: []string{"severino-hq-secrets.service", "sysinit.target", `var-lib-severino\x2dhq-automation.mount`, "-.mount", `srv-example\x20disk.mount`},
	}, {
		Unit: "example.timer", Load: "loaded", FileState: "enabled", Active: "active", Sub: "waiting", Result: "success", Condition: "no",
		LastTriggerAt: "2026-01-02T03:05:00Z", NextElapseAt: "2026-01-02T03:09:00Z", Activates: "example.service", ReadAt: readAt, Requires: []string{},
	}, {
		Unit: "gone.service", Load: "not-found", Active: "inactive", Sub: "dead", Result: "success", Condition: "no", ReadAt: readAt, Requires: []string{},
	}}
	if err != nil || !reflect.DeepEqual(records, want) {
		t.Fatalf("records\n%+v (%v)\nwant\n%+v", records, err, want)
	}
}

// A timer counted from a boot or its unit's last run has its next elapse on
// the monotonic clock alone, which the reading places on the wall clock by the
// instant the timer went active; a calendar schedule that elapses first wins.
func TestATimerCountedFromARunSaysWhenItNextElapses(t *testing.T) {
	timer := Unit{ActiveEnter: at(3, 20), ActiveEnterSinceBoot: time.Minute, NextInUptime: 61*time.Minute + 30500*time.Millisecond}
	for want, calendar := range map[string]time.Time{"2026-01-02T04:03:50Z": {}, "2026-01-02T03:20:00Z": at(20, 0)} {
		timer.NextElapse = calendar
		if got := instant(nextElapse(timer)); got != want {
			t.Errorf("calendar %v: next elapse %q, want %q", calendar, got, want)
		}
	}
}

// A shipped unit systemd states in words the contract does not admit, or
// does not answer for, fails the read, which keeps HQ's last one.
func TestAShippedUnitNotReadFailsTheReading(t *testing.T) {
	good := Unit{LoadState: "loaded", ActiveState: "active", SubState: "running"}
	edited := func(edit func(*Unit)) statedUnits {
		unit := good
		edit(&unit)
		return statedUnits{"example.service": unit}
	}
	for name, units := range map[string]Units{
		"no answer":                 muteUnits{all: true},
		"which services not stated": muteUnits{statedUnits: statedUnits{"example.service": good}},
		"no state":                  edited(func(u *Unit) { u.ActiveState = "" }),
		"a state that is no word":   edited(func(u *Unit) { u.SubState = "running; rm -rf" }),
		"a result that is no word":  edited(func(u *Unit) { u.Result = "it failed badly" }),
		"a name that is no unit":    edited(func(u *Unit) { u.ID = "../etc/passwd" }),
		"a name half escaped":       edited(func(u *Unit) { u.ID = `run-a\x2.mount` }),
		"a start that is no unit":   edited(func(u *Unit) { u.Activates = "a/b.service" }),
	} {
		if records, err := unitsRead(t, units, "example.service"); err == nil {
			t.Errorf("%s: read %+v", name, records)
		}
	}
}

// A title or a status the contract does not admit is left out, and the unit is
// read without it.
func TestWordsTheContractRefusesAreLeftOut(t *testing.T) {
	for _, words := range []string{"example\x1b[2Jcleared", "/run/example/token", "EXAMPLE_TOKEN=sentinel-value", strings.Repeat("a", 1000)} {
		record, ok := unitRecord(Unit{ID: "example.service", LoadState: "loaded", ActiveState: "active", SubState: "running", Description: words}, "")
		if !ok || record.Title != "" {
			t.Errorf("%q: %+v", words, record)
		}
	}
	if !unitTitle("Example") || !unitSaid("Example") {
		t.Error("plain words are refused")
	}
}

// A service outside the shipped set is read when systemd restarted it on its
// own or holds it as failed, as a oneshot instance whose run failed is. A name
// the contract does not admit is passed over, and a socket's instance for one
// connection is that connection's.
func TestAServiceHQDoesNotShipIsReadOnceItRestartsOrFails(t *testing.T) {
	steady := Unit{LoadState: "loaded", ActiveState: "active", SubState: "running"}
	restarted, failed := steady, steady
	restarted.NRestarts, restarted.StatusText, restarted.ActiveEnter = 4127, "Uploading to example.com", at(5, 1)
	failed.ActiveState, failed.SubState = "failed", "failed"
	units := statedUnits{
		"example.service": restarted, "example-steady.service": steady, "example-upload.service": restarted,
		"example-pull@7ad6909.service": failed, `example-a\x2db.service`: restarted, "example upload.service": restarted,
		"example-ssh@7-4410-192.0.2.10:22-198.51.100.7:40122.service": failed, "example-failed.timer": failed,
	}

	records, err := unitsRead(t, units, "example.service")
	if err != nil {
		t.Fatal(err)
	}

	var foreign []string
	for _, record := range records {
		if record.Foreign != (record.Unit != "example.service") {
			t.Errorf("read %+v", record)
		}
		if record.Foreign {
			foreign = append(foreign, record.Unit)
		}
	}
	if want := []string{`example-a\x2db.service`, "example-pull@7ad6909.service", "example-upload.service"}; !slices.Equal(foreign, want) {
		t.Errorf("read %v beside the shipped set, want %v", foreign, want)
	}
	if last := records[len(records)-1]; last.Restarts != 4127 || last.ActiveAt != "2026-01-02T03:05:01Z" {
		t.Errorf("restarting %+v", last)
	}
}

// A failed service HQ does not ship keeps what it said where its unit file is
// the operator's own, by the file systemd loaded it from, and no other does.
func TestOnlyTheOperatorsOwnUnitKeepsWhatItSaid(t *testing.T) {
	const said = "the upload to example.com was refused"
	for name, c := range map[string]struct {
		load, fragment, said, kept string
	}{
		"the operator's":          {"loaded", "/etc/systemd/system/example.service", said, said},
		"an instance of theirs":   {"loaded", "/etc/systemd/system/example@.service", said, said},
		"past the bound":          {"loaded", "/etc/systemd/system/example.service", strings.Repeat("a", 1000), ""},
		"a package's":             {"loaded", "/usr/lib/systemd/system/example.service", said, ""},
		"a package's, masked":     {"masked", "/etc/systemd/system/example.service", said, ""},
		"a generator's":           {"loaded", "/run/systemd/generator/example.service", said, ""},
		"a transient one":         {"loaded", "/run/systemd/transient/example.service", said, ""},
		"an attached image's":     {"loaded", "/etc/systemd/system.attached/example.service", said, ""},
		"one with no file at all": {"loaded", "", said, ""},
	} {
		records, err := unitsRead(t, statedUnits{"example@one.service": {
			LoadState: c.load, FragmentPath: c.fragment, ActiveState: "failed", SubState: "failed", StatusText: c.said,
		}})
		if err != nil || len(records) != 1 || !records[0].Foreign || records[0].Status != c.kept {
			t.Errorf("%s: read %+v (%v), want its status %q", name, records, err, c.kept)
		}
	}
}
