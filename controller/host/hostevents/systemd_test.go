package hostevents

import (
	"context"
	"strconv"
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
		return jobs{signals, closed{}}, nil
	}, opened
}

// Each job's end the contract names is told at once, by its unit's name and
// the job's result, the dependency run's, HQ's own passes' and runs' and each
// key's probe's as their own events; a job that ended any other way, one of
// HQ's own passes or runs that ended done, or a unit no reading of the
// machine's units holds (a scope systemd makes and forgets, a socket's
// instance for one connection), is not.
func TestAJobsEndIsToldAsTheUnitsJob(t *testing.T) {
	source, opened := bus(t)
	told, _ := watch(t, source)
	signals := arrived(t, opened)

	signals <- jobRemovedSignal(4018, host.ControllerUnit, "done")
	signals <- jobRemovedSignal(4019, host.GlanceUnit, "done")
	signals <- jobRemovedSignal(4024, host.AutomationUnit, "done")
	signals <- jobRemovedSignal(4020, "example-pull@0123abc.service", "done")
	signals <- jobRemovedSignal(4021, "example-pull@4567def.service", "failed")
	signals <- jobRemovedSignal(4022, "example-check.service", "skipped")
	signals <- jobRemovedSignal(4023, host.RenovateUnit, "done")
	signals <- jobRemovedSignal(4025, "docker-0123456789ab.scope", "done")
	signals <- jobRemovedSignal(4026, "session-1.scope", "done")
	// Each shape systemd names a connection's instance in, before 258 and since.
	signals <- jobRemovedSignal(4027, "systemd-creds@3895-24569-2173777_10558981-0.service", "done")
	signals <- jobRemovedSignal(4028, "example-syslog@2602-24634-192.0.2.10:6514-198.51.100.7:52333.service", "done")
	signals <- jobRemovedSignal(4029, "example-ssh@7-192.0.2.10:22-198.51.100.7:40122.service", "failed")
	signals <- jobRemovedSignal(4030, "example-ssh@8-2001:db8::1:22-2001:db8::7:40123.service", "done")
	signals <- jobRemovedSignal(4031, "example-ssh@9-1201-0.service", "done")
	signals <- jobRemovedSignal(4032, "example-ssh@10-4410-unknown.service", "done")
	signals <- jobRemovedSignal(4033, host.ControllerUnit, "failed")
	signals <- jobRemovedSignal(4034, host.GlanceUnit, "timeout")
	signals <- jobRemovedSignal(4035, host.AutomationUnit, "canceled")
	signals <- jobRemovedSignal(4036, host.SignProbeOf(host.SignWeb), "done")
	signals <- jobRemovedSignal(4037, host.SignProbeOf(host.SignController), "failed")

	events := arrivals(t, arrived(t, told))
	want := []struct {
		event        runtime.HostEvent
		result, unit string
	}{
		{runtime.HostEventUnitJob, "done", "example-pull@0123abc.service"},
		{runtime.HostEventUnitJob, "failed", "example-pull@4567def.service"},
		{runtime.HostEventDependencyRun, "done", host.RenovateUnit},
		{"own_run", "failed", host.ControllerUnit},
		{"own_run", "timeout", host.GlanceUnit},
		{"own_run", "canceled", host.AutomationUnit},
		{"sign_in_key", "done", host.SignProbeOf(host.SignWeb)},
		{"manager_key", "failed", host.SignProbeOf(host.SignController)},
	}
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

// One stream that ends ends the read of every stream, which begins again by
// telling HQ it reconnected, so HQ reads whatever either missed.
func TestABusThatClosesIsReadAgain(t *testing.T) {
	socket, asked := fakeEngine(t)
	source, opened := bus(t)
	_, reconnected := watch(t, docker(socket), source)

	arrived(t, asked)
	close(arrived(t, opened))
	arrived(t, reconnected)
	arrived(t, asked)
	arrived(t, opened)
	arrived(t, reconnected)
}
