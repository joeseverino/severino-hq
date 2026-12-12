package hostevents

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// systemd's manager on the system bus (org.freedesktop.systemd1(5)).
const (
	systemdName    = "org.freedesktop.systemd1"
	systemdPath    = dbus.ObjectPath("/org/freedesktop/systemd1")
	systemdManager = systemdName + ".Manager"
	jobRemoved     = "JobRemoved"
)

// Systemd is the source of each job systemd ends as the contract's
// HostJobResult names, for any unit on the machine. systemd sends
// JobRemoved only to a client that asked with Subscribe, and stops when that
// client's connection closes.
func Systemd() Source {
	return func(ctx context.Context) (Stream, error) {
		conn, err := dbus.ConnectSystemBus(dbus.WithContext(ctx))
		if err != nil {
			return nil, err
		}
		// The bus delivers only what the manager itself sent, so no other
		// client of the bus can speak for it.
		if err := conn.AddMatchSignalContext(ctx,
			dbus.WithMatchSender(systemdName), dbus.WithMatchObjectPath(systemdPath),
			dbus.WithMatchInterface(systemdManager), dbus.WithMatchMember(jobRemoved),
		); err != nil {
			conn.Close()
			return nil, err
		}
		signals := make(chan *dbus.Signal, 16)
		conn.Signal(signals)
		if err := conn.Object(systemdName, systemdPath).CallWithContext(ctx, systemdManager+".Subscribe", 0).Err; err != nil {
			conn.Close()
			return nil, err
		}
		return jobs{signals, conn}, nil
	}
}

// errBusClosed is the bus connection ending, as it does when dbus restarts.
var errBusClosed = errors.New("the system bus closed")

type jobs struct {
	signals <-chan *dbus.Signal
	conn    interface{ Close() error }
}

func (j jobs) Close() error { return j.conn.Close() }

// Read hands each job end HQ is told of to heard, in order.
func (j jobs) Read(ctx context.Context, heard chan<- runtime.InboundArrival) error {
	for {
		var signal *dbus.Signal
		select {
		case <-ctx.Done():
			return ctx.Err()
		case received, open := <-j.signals:
			if !open {
				return errBusClosed
			}
			signal = received
		}
		if event, told := jobArrival(signal, time.Now()); told {
			if err := hand(ctx, heard, event); err != nil {
				return err
			}
		}
	}
}

// jobArrival is a JobRemoved(id, job, unit, result) as HQ is told it, the
// result after the event's dot, or false for any other signal or result. The
// signal carries no time, so its delivery id is systemd's job id, which no
// other job of this boot shares, and when it was heard.
func jobArrival(signal *dbus.Signal, heard time.Time) (runtime.InboundArrival, bool) {
	if signal.Path != systemdPath || signal.Name != systemdManager+"."+jobRemoved || len(signal.Body) != 4 {
		return runtime.InboundArrival{}, false
	}
	id, idOK := signal.Body[0].(uint32)
	unit, unitOK := signal.Body[2].(string)
	result, resultOK := signal.Body[3].(string)
	if !idOK || !unitOK || !resultOK || unit == "" || !runtime.HostJobResult(result).Valid() {
		return runtime.InboundArrival{}, false
	}
	// A unit no reading of the machine's units holds (a scope of a login, a
	// container or a snap, a socket's instance for one connection) asks for
	// a read that finds nothing of it, and a pass's own container scope
	// would ask for the next pass.
	if !host.IsUnit(unit) {
		return runtime.InboundArrival{}, false
	}
	event := runtime.HostEventUnitJob
	switch unit {
	case host.ControllerUnit, host.GlanceUnit, host.AutomationUnit:
		// HQ's own passes and runs: one that ended done is its work, and one
		// that did not is its own event, which asks no read, since the read
		// rings the controller and a failed pass would ask the next.
		if result == string(runtime.HostJobResultDone) {
			return runtime.InboundArrival{}, false
		}
		event = runtime.HostEventOwnRun
	case host.RenovateUnit:
		// The dependency run's end is its outcome, which HQ reads at once
		// rather than comparing two readings' times.
		event = runtime.HostEventDependencyRun
	case host.SignProbeOf(host.SignWeb):
		// A key's probe ends once a key provisioned or renewed is proved
		// (severino-hq-sign-probe@.path), so HQ reads again the key it shows.
		event = runtime.HostEventSignInKey
	case host.SignProbeOf(host.SignController):
		event = runtime.HostEventManagerKey
	}
	heard = heard.UTC().Truncate(time.Microsecond)
	return runtime.InboundArrival{
		Provider:   runtime.InboundProviderHost,
		Event:      string(event) + "." + result,
		Subject:    unit,
		DeliveryID: fmt.Sprintf("job-%d-%d", id, heard.UnixNano()),
		ReceivedAt: heard,
	}, true
}
