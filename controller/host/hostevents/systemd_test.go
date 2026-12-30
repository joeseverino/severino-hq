package hostevents

import (
	"context"
	"errors"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/godbus/dbus/v5"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// jobRemovedSignal is systemd's JobRemoved(u id, o job, s unit, s result), as
// org.freedesktop.systemd1(5) declares it on the manager's object.
func jobRemovedSignal(id uint32, unit, result string) *dbus.Signal {
	return &dbus.Signal{
		Sender: ":1.0",
		Path:   "/org/freedesktop/systemd1",
		Name:   "org.freedesktop.systemd1.Manager.JobRemoved",
		Body:   []any{id, dbus.ObjectPath("/org/freedesktop/systemd1/job/" + strconv.FormatUint(uint64(id), 10)), unit, result},
	}
}

// shippedMount is a unit HQ ships that works only while active.
const shippedMount = "run-example.mount"

type closed struct{}

func (closed) Close() error { return nil }

// bus is a systemd source whose signals the test sends; each open of it
// arrives on opened, and closing a read's signals ends that read.
func bus(t *testing.T) (source Source, opened chan chan *dbus.Signal) {
	t.Helper()
	opened = make(chan chan *dbus.Signal, 8)
	return func(context.Context) (Stream, error) {
		signals := make(chan *dbus.Signal, 8)
		opened <- signals
		return listening(signals, closed{}, []string{shippedMount}, nil), nil
	}, opened
}

// Each job's end that is news, that of a mount HQ ships always, is told at once, by its unit's name and
// the job's result, the dependency run's, HQ's own passes' and runs' and each
// key's probe's as their own events; a job that ended any other way, a
// unit's or one of HQ's own passes' or runs' that ended done, another's that was canceled, or a unit no reading of the
// machine's units holds (a scope systemd makes and forgets, a socket's
// instance for one connection), is not.
func TestAJobsEndIsToldAsTheUnitsJob(t *testing.T) {
	source, opened := bus(t)
	told, _ := watch(t, source)
	signals := arrived(t, opened)

	type job struct {
		event        runtime.HostEvent
		result, unit string
	}
	var want []job
	for id, ended := range []job{
		{"", "done", host.ControllerUnit}, {"", "done", host.GlanceUnit}, {"", "done", host.AutomationUnit},
		{"", "done", "example-pull@0123abc.service"},
		{runtime.HostEventUnitJob, "done", shippedMount}, {"", "done", "srv-example.mount"},
		{"", "done", "user-1000.slice"}, {"", "canceled", "user@1000.service"}, {runtime.HostEventUnitJob, "failed", "user@1000.service"},
		{runtime.HostEventUnitJob, "failed", "example-pull@4567def.service"},
		{"", "skipped", "example-check.service"},
		{runtime.HostEventDependencyRun, "done", host.RenovateUnit},
		{"", "done", "docker-0123456789ab.scope"}, {"", "done", "session-1.scope"},
		// Each shape systemd names a connection's instance in, before 258 and since.
		{"", "done", "systemd-creds@3895-24569-2173777_10558981-0.service"},
		{"", "done", "example-syslog@2602-24634-192.0.2.10:6514-198.51.100.7:52333.service"},
		{"", "failed", "example-ssh@7-192.0.2.10:22-198.51.100.7:40122.service"},
		{"", "done", "example-ssh@8-2001:db8::1:22-2001:db8::7:40123.service"},
		{"", "done", "example-ssh@9-1201-0.service"}, {"", "done", "example-ssh@10-4410-unknown.service"},
		{"own_run", "failed", host.ControllerUnit}, {"own_run", "timeout", host.GlanceUnit}, {"own_run", "canceled", host.AutomationUnit},
		{"sign_in_key", "done", host.SignProbeOf(host.SignWeb)}, {"manager_key", "failed", host.SignProbeOf(host.SignController)},
	} {
		signals <- jobRemovedSignal(uint32(4018+id), ended.unit, ended.result)
		if ended.event != "" {
			want = append(want, ended)
		}
	}
	events := arrivals(t, told, len(want))
	if len(events) != len(want) {
		t.Fatalf("told %+v, want each unit job's end, the dependency run's, each own run's that went wrong and each key probe's", events)
	}
	for index, want := range want {
		got := events[index]
		if got.Provider != runtime.InboundProviderHost || got.Event != string(want.event)+"."+want.result || got.Subject != want.unit {
			t.Errorf("told %+v, want %s of %s", got, want.result, want.unit)
		}
	}
}

// stateSignal is systemd's PropertiesChanged(s interface, a{sv} changed, as
// invalidated) of unit, whose object's path escapes its name.
func stateSignal(unit, state string) *dbus.Signal {
	escaped := strings.NewReplacer("-", "_2d", ".", "_2e", "@", "_40").Replace(unit)
	return &dbus.Signal{
		Sender: ":1.0",
		Path:   dbus.ObjectPath("/org/freedesktop/systemd1/unit/" + escaped),
		Name:   "org.freedesktop.DBus.Properties.PropertiesChanged",
		Body:   []any{"org.freedesktop.systemd1.Unit", map[string]dbus.Variant{"ActiveState": dbus.MakeVariant(state)}, []string{}},
	}
}

// A unit HQ may hold running, since a pass read it up, is told once it ends:
// one of HQ's own runs too, with a job of its own or none, and between
// passes, since one under way would answer the ask with what it read before.
// The pass's own run asks nothing, nor does a unit no pass saw, nor one HQ
// does not ship (a login session's, another's oneshot) unless it failed.
func TestAUnitAPassReadRunningIsToldOnceItEnds(t *testing.T) {
	const running, resident, before = "example-check.service", "example-served.service", "example-up-before.service"
	signals := make(chan *dbus.Signal)
	reported := []string{running, resident, before, host.ControllerUnit, host.AutomationUnit}
	stream := listening(signals, closed{}, reported, map[string]string{before: "active", "example-idle.service": "inactive"})
	heard := make(chan runtime.InboundArrival, 64)
	go func() { _ = stream.Read(t.Context(), heard) }()

	stands := func(state string, units ...string) {
		for _, unit := range units {
			signals <- stateSignal(unit, state)
		}
	}
	hears := func(when string, want ...string) {
		t.Helper()
		// Taken only once everything before it was handled.
		signals <- &dbus.Signal{}
		var got []string
		for len(heard) > 0 {
			event := <-heard
			got = append(got, event.Event+" "+event.Subject)
		}
		if !slices.Equal(got, want) {
			t.Errorf("%s: told %q, want %q", when, got, want)
		}
	}

	stands("activating", running)
	stands("inactive", running)
	signals <- jobRemovedSignal(1, running, "done")
	hears("a run no pass read")

	stands("active", resident)
	stands("activating", running, host.ControllerUnit)
	stands("activating", host.AutomationUnit)
	stands("inactive", running)
	signals <- jobRemovedSignal(2, running, "done")
	hears("a run that ends while the pass that read it is under way")
	stands("inactive", host.ControllerUnit)
	signals <- jobRemovedSignal(3, host.ControllerUnit, "done")
	hears("that pass over", "unit.job.done "+running)

	stands("inactive", host.AutomationUnit)
	signals <- jobRemovedSignal(4, host.AutomationUnit, "done")
	hears("HQ's own run that outlasts the pass", "unit.job.done "+host.AutomationUnit)
	stands("failed", resident)
	stands("inactive", before)
	hears("two that end with no job", "unit.job.failed "+resident, "unit.job.done "+before)

	stands("activating", running)
	stands("inactive", running)
	hears("the next run, which no pass read")

	others := []string{"user-1000.slice", "user@1000.service", "example-beat.service"}
	stands("active", others...)
	stands("activating", host.ControllerUnit)
	stands("inactive", host.ControllerUnit)
	stands("inactive", others...)
	for _, unit := range others {
		signals <- jobRemovedSignal(5, unit, "done")
	}
	hears("units HQ does not ship, up through a pass")
	stands("active", others...)
	stands("activating", host.ControllerUnit)
	stands("inactive", host.ControllerUnit)
	stands("failed", others[2])
	hears("one of them that failed with no job", "unit.job.failed "+others[2])
}

// A unit's job is told where the unit went wrong, once however often it does,
// and where it then ends well, though it failed or was cleared with no job of
// its own or before the bus was read; a dependency run and a pass of HQ's own
// that went wrong are told each time. Nothing is held of a unit that stands
// well, whatever names systemd makes for one run.
func TestAUnitsJobIsToldOnlyWhereItSaysSomethingNew(t *testing.T) {
	const unit, before = "example-pull.service", "example-failed-before.service"
	signals := make(chan *dbus.Signal)
	stream := listening(signals, closed{}, nil, map[string]string{before: "failed"})
	heard, ended := make(chan runtime.InboundArrival, 64), make(chan error)
	go func() { ended <- stream.Read(t.Context(), heard) }()

	ends := func(unit, result string) { signals <- jobRemovedSignal(1, unit, result) }
	// Each state a unit passes through as its job runs is said before the job's end.
	runs := func(state, result string) {
		signals <- stateSignal(unit, "activating")
		signals <- stateSignal(unit, state)
		ends(unit, result)
	}
	hears := func(when string, want ...string) {
		t.Helper()
		// Taken only once everything before it was handled.
		signals <- stateSignal(unit, "activating")
		var got []string
		for len(heard) > 0 {
			got = append(got, (<-heard).Event)
		}
		if !slices.Equal(got, want) {
			t.Errorf("%s: told %q, want %q", when, got, want)
		}
	}

	runs("inactive", "done")
	runs("inactive", "done")
	for id := range 100 {
		ends("example-run-"+strconv.Itoa(id)+".service", "done")
	}
	hears("units that end done")
	ends(before, "done")
	ends(before, "done")
	hears("one that had failed before, recovered", "unit.job.done")
	runs("failed", "failed")
	runs("failed", "failed")
	hears("a unit that keeps failing", "unit.job.failed")
	runs("inactive", "done")
	runs("inactive", "done")
	hears("one that recovers", "unit.job.done")
	signals <- stateSignal(unit, "failed")
	runs("active", "done")
	hears("one that died while it ran, started again", "unit.job.done")
	runs("failed", "failed")
	signals <- stateSignal(unit, "inactive")
	runs("failed", "failed")
	hears("one cleared that fails again", "unit.job.failed", "unit.job.failed")
	signals <- stateSignal(unit, "inactive")
	runs("inactive", "done")
	hears("one cleared that ends well", "unit.job.done")
	ends(host.ControllerUnit, "failed")
	ends(host.ControllerUnit, "failed")
	ends(host.RenovateUnit, "done")
	ends(host.RenovateUnit, "done")
	hears("HQ's own runs", "own_run.failed", "own_run.failed", "dependency_run.done", "dependency_run.done")

	signals <- &dbus.Signal{
		Path: "/org/freedesktop/systemd1", Name: "org.freedesktop.systemd1.Manager.StartupFinished",
		Body: []any{uint64(0), uint64(0), uint64(1), uint64(0), uint64(2), uint64(3)},
	}
	hears("the machine has started", "machine.started")

	close(signals)
	if err := <-ended; !errors.Is(err, errBusClosed) || len(stream.amiss) != 0 {
		t.Errorf("ended %v, holding %q of units that all stand well", err, stream.amiss)
	}
}

// The watcher's own start, and each stream it loses, are a gap HQ closes by
// reading again: one stream that ends, the bus or Docker's, ends the read of
// every stream, which begins again by telling HQ it reconnected.
func TestAStreamThatEndsIsReadAgain(t *testing.T) {
	socket, asked := fakeEngine(t, stream{hold: true}, stream{})
	source, opened := bus(t)
	_, reconnected := watch(t, docker(socket), source)

	arrived(t, asked)
	close(arrived(t, opened))
	arrived(t, reconnected)
	// Docker's second answer ends at once.
	arrived(t, asked)
	arrived(t, reconnected)
	arrived(t, asked)
	arrived(t, reconnected)
}
