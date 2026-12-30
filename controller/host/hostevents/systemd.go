package hostevents

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"net/url"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/joeseverino/severino-hq/controller/host"
	"github.com/joeseverino/severino-hq/controller/host/systemd"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// jobRemoved is the manager's signal of a job's end, and startupFinished its
// one signal, for each start of the machine, that no job of it is left
// (org.freedesktop.systemd1(5)).
const (
	jobRemoved      = "JobRemoved"
	startupFinished = "StartupFinished"
)

// PropertiesChanged is a unit's own object's signal that its state moved.
const (
	unitPath          = systemd.Path + "/unit"
	unitInterface     = systemd.Name + ".Unit"
	properties        = "org.freedesktop.DBus.Properties"
	propertiesChanged = "PropertiesChanged"
)

// Systemd is the source of each job systemd ends as the contract's
// HostJobResult names: of any unit on the machine that went wrong or has
// recovered (jobs.news), and of a unit HQ ships, those under dir, that HQ may
// hold running (jobs.ended). It is the source of the machine's start too, which a
// watcher that began after it tells by reconnecting (Watcher). systemd sends
// its signals only to a client that asked with Subscribe, and stops when that
// client's connection closes.
func Systemd(dir string) Source {
	return func(ctx context.Context) (Stream, error) {
		shipped, err := host.Shipped(dir)
		if err != nil {
			return nil, err
		}
		reported, err := host.Reported(dir, shipped)
		if err != nil {
			return nil, err
		}
		conn, err := systemd.Connect(dbus.WithContext(ctx), dbus.WithSignalHandler(dbus.NewSequentialSignalHandler()))
		if err != nil {
			return nil, err
		}
		// The bus delivers only what the manager itself sent, so no other
		// client of the bus can speak for it.
		for _, match := range [][]dbus.MatchOption{
			{dbus.WithMatchObjectPath(systemd.Path), dbus.WithMatchInterface(systemd.Manager), dbus.WithMatchMember(jobRemoved)},
			{dbus.WithMatchObjectPath(systemd.Path), dbus.WithMatchInterface(systemd.Manager), dbus.WithMatchMember(startupFinished)},
			{dbus.WithMatchPathNamespace(unitPath), dbus.WithMatchInterface(properties), dbus.WithMatchMember(propertiesChanged), dbus.WithMatchArg(0, unitInterface)},
		} {
			if err := conn.AddMatchSignalContext(ctx, append(match, dbus.WithMatchSender(systemd.Name))...); err != nil {
				conn.Close()
				return nil, err
			}
		}
		signals := make(chan *dbus.Signal, 16)
		conn.Signal(signals)
		if err := conn.Object(systemd.Name, systemd.Path).CallWithContext(ctx, systemd.Manager+".Subscribe", 0).Err; err != nil {
			conn.Close()
			return nil, err
		}
		// Asked once every later change is heard, so none falls between.
		states, err := systemd.States(ctx, conn)
		if err != nil {
			conn.Close()
			return nil, err
		}
		return listening(signals, conn, reported, states), nil
	}
}

// errBusClosed is the bus connection ending, as it does when dbus restarts.
var errBusClosed = errors.New("the system bus closed")

type jobs struct {
	signals <-chan *dbus.Signal
	conn    interface{ Close() error }
	// reported is each unit HQ ships, whose every state its reading holds. Of
	// any other it holds one that failed or restarts on its own, so a login
	// session or a timer of the machine's own that ran well is no news.
	reported []string
	// amiss is each unit HQ may hold failed: the event last told of its job,
	// or "" where its state moved with no job. A unit not in it stands as
	// done, so the names systemd makes for one run or one session cost nothing.
	amiss map[string]string
	// up is each unit that is neither inactive nor failed now. held is each
	// that was up while a pass ran, which HQ may hold running, with how it
	// has ended since: "" while it is still up.
	up   map[string]bool
	held map[string]runtime.HostJobResult
}

// listening is the stream of signals, on a machine whose units stand in
// states, HQ's own those reported: HQ reads them as the stream opens.
func listening(signals <-chan *dbus.Signal, conn interface{ Close() error }, reported []string, states map[string]string) jobs {
	j := jobs{signals, conn, reported, map[string]string{}, map[string]bool{}, map[string]runtime.HostJobResult{}}
	for unit, state := range states {
		if !host.IsUnit(unit) {
			continue
		}
		j.stands(unit, state)
		if state == "failed" {
			j.amiss[unit] = unitJob + string(runtime.HostJobResultFailed)
		}
	}
	return j
}

const unitJob = string(runtime.HostEventUnitJob) + "."

// news is whether event says of its unit what HQ was not told: that it went
// wrong, once for each way it did, or that one gone wrong has ended done, or
// that one of HQ's which works only while active was started or stopped. A
// run of the dependency updates or of HQ's own and a key's probe are each
// news whatever the one before said.
func (j jobs) news(event runtime.InboundArrival) bool {
	if !strings.HasPrefix(event.Event, unitJob) {
		return true
	}
	last, amiss := j.amiss[event.Subject]
	reported := slices.Contains(j.reported, event.Subject)
	switch runtime.HostJobResult(strings.TrimPrefix(event.Event, unitJob)) {
	case runtime.HostJobResultDone:
		delete(j.amiss, event.Subject)
		return amiss || reported && runtime.HostKeptActive(filepath.Ext(event.Subject)).Valid()
	case runtime.HostJobResultCanceled:
		// It leaves its unit as it stood, failed or not.
		if !reported {
			return false
		}
	}
	j.amiss[event.Subject] = event.Event
	return last != event.Event
}

// stands keeps whether unit is up, and how one HQ may hold running ended. A
// pass reads every unit as it begins, so each that is up while one runs may
// be held so.
func (j jobs) stands(unit, state string) {
	var result runtime.HostJobResult
	switch state {
	case "inactive":
		result = runtime.HostJobResultDone
	case "failed":
		result = runtime.HostJobResultFailed
	}
	passing := j.up[host.ControllerUnit]
	if _, held := j.held[unit]; held {
		j.held[unit] = result
	}
	if result != "" {
		delete(j.up, unit)
		return
	}
	j.up[unit] = true
	switch {
	case passing:
		j.hold(unit)
	case unit == host.ControllerUnit:
		for unit := range j.up {
			j.hold(unit)
		}
	}
}

// hold is a pass reading unit up. The controller's own unit is always read so,
// since the reading is its run's, and one that works only while active has
// each of its jobs told (news).
func (j jobs) hold(unit string) {
	if unit != host.ControllerUnit && !runtime.HostKeptActive(filepath.Ext(unit)).Valid() {
		j.held[unit] = ""
	}
}

// ended is the end of each unit a pass read up, whether or not a job ended it:
// one HQ ships, which HQ may hold running, and any that failed. It is told between passes: one under way read the
// units before the end, and would answer the ask with that.
func (j jobs) ended(heard time.Time) []runtime.InboundArrival {
	if j.up[host.ControllerUnit] {
		return nil
	}
	heard = heard.UTC().Truncate(time.Microsecond)
	var told []runtime.InboundArrival
	for _, unit := range slices.Sorted(maps.Keys(j.held)) {
		result := j.held[unit]
		if result == "" {
			continue
		}
		delete(j.held, unit)
		if result == runtime.HostJobResultDone && !slices.Contains(j.reported, unit) {
			continue
		}
		event := unitJob + string(result)
		delete(j.amiss, unit)
		if result == runtime.HostJobResultFailed {
			j.amiss[unit] = event
		}
		told = append(told, runtime.InboundArrival{
			Provider:   runtime.InboundProviderHost,
			Event:      event,
			Subject:    unit,
			DeliveryID: fmt.Sprintf("ended-%d-%d", heard.UnixNano(), len(told)),
			ReceivedAt: heard,
		})
	}
	return told
}

// moved keeps how a unit whose state moved stands, and has its next job told,
// however it ends, where it failed or was cleared with no job of its own (a
// service that died running, reset-failed): a sweep may have read the state
// between.
func (j jobs) moved(signal *dbus.Signal) {
	escaped, ours := strings.CutPrefix(string(signal.Path), string(unitPath)+"/")
	if !ours || signal.Name != properties+"."+propertiesChanged || len(signal.Body) != 3 || signal.Body[0] != unitInterface {
		return
	}
	changed, _ := signal.Body[1].(map[string]dbus.Variant)
	state, _ := changed["ActiveState"].Value().(string)
	// systemd writes every other byte of a unit's name as _ and its two hex digits.
	unit, err := url.PathUnescape(strings.ReplaceAll(escaped, "_", "%"))
	if err != nil || state == "" || !host.IsUnit(unit) {
		return
	}
	j.stands(unit, state)
	if _, amiss := j.amiss[unit]; state == "failed" && !amiss || state == "inactive" && amiss {
		j.amiss[unit] = ""
	}
}

func (j jobs) Close() error { return j.conn.Close() }

// Read hands each event HQ is told of to heard, in order.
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
		j.moved(signal)
		for _, event := range j.ended(time.Now()) {
			if err := hand(ctx, heard, event); err != nil {
				return err
			}
		}
		if event, told := arrival(signal, time.Now()); told && j.news(event) {
			if err := hand(ctx, heard, event); err != nil {
				return err
			}
		}
	}
}

// arrival is signal as HQ is told it, or false for one it is not told.
func arrival(signal *dbus.Signal, heard time.Time) (runtime.InboundArrival, bool) {
	heard = heard.UTC().Truncate(time.Microsecond)
	if signal.Path == systemd.Path && signal.Name == systemd.Manager+"."+startupFinished {
		return runtime.InboundArrival{
			Provider:   runtime.InboundProviderHost,
			Event:      string(runtime.HostEventMachineStarted),
			DeliveryID: fmt.Sprintf("started-%d", heard.UnixNano()),
			ReceivedAt: heard,
		}, true
	}
	return jobArrival(signal, heard)
}

// jobArrival is a JobRemoved(id, job, unit, result) as HQ is told it, the
// result after the event's dot, or false for any other signal or result. The
// signal carries no time, so its delivery id is systemd's job id, which no
// other job of this boot shares, and when it was heard.
func jobArrival(signal *dbus.Signal, heard time.Time) (runtime.InboundArrival, bool) {
	if signal.Path != systemd.Path || signal.Name != systemd.Manager+"."+jobRemoved || len(signal.Body) != 4 {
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
	return runtime.InboundArrival{
		Provider:   runtime.InboundProviderHost,
		Event:      string(event) + "." + result,
		Subject:    unit,
		DeliveryID: fmt.Sprintf("job-%d-%d", id, heard.UnixNano()),
		ReceivedAt: heard,
	}, true
}
