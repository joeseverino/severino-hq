// Package systemd asks this host's systemd for the state of its units on the
// system bus (org.freedesktop.systemd1(5)), each property in the type systemd
// declares. It is apart from package host, whose records the controller reads,
// so the controller links no bus client.
package systemd

import (
	"context"
	"fmt"
	"maps"
	"math"
	"slices"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/joeseverino/severino-hq/controller/host"
)

// systemd's manager on the system bus.
const (
	Name    = "org.freedesktop.systemd1"
	Path    = dbus.ObjectPath("/org/freedesktop/systemd1")
	Manager = Name + ".Manager"
)

// Connect opens the system bus at its own address, never one an environment
// names: root acts on what systemd answers here.
func Connect(options ...dbus.ConnOption) (*dbus.Conn, error) {
	return dbus.Connect("unix:path=/run/dbus/system_bus_socket", options...)
}

// answerBound is how long one call waits: sd-bus's own default, which
// systemctl waits.
const answerBound = 25 * time.Second

// bus is systemd as asked over one connection, made when it is first needed.
type bus struct {
	connect func() (*dbus.Conn, error)
}

// Units asks the systemd of the machine this program runs on.
func Units() host.Units {
	return bus{sync.OnceValues(func() (*dbus.Conn, error) { return Connect() })}
}

func (b bus) call(ctx context.Context, path dbus.ObjectPath, method string, answer any, args ...any) error {
	conn, err := b.connect()
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, answerBound)
	defer cancel()
	return conn.Object(Name, path).CallWithContext(ctx, method, 0, args...).Store(answer)
}

// Unit has systemd load the unit, as it does for whoever asks for one, and
// reads every property of it at once: the empty interface is all of them.
func (b bus) Unit(ctx context.Context, name string) (host.Unit, error) {
	var at dbus.ObjectPath
	if err := b.call(ctx, Path, Manager+".LoadUnit", &at, name); err != nil {
		return host.Unit{}, err
	}
	var stated map[string]dbus.Variant
	if err := b.call(ctx, at, "org.freedesktop.DBus.Properties.GetAll", &stated, ""); err != nil {
		return host.Unit{}, err
	}
	return unitOf(stated)
}

func (b bus) Loaded(ctx context.Context, glob string) ([]string, error) {
	states, err := b.listed(ctx, glob)
	return slices.Sorted(maps.Keys(states)), err
}

// States is the ActiveState of each unit systemd holds, by its name, asked over conn.
func States(ctx context.Context, conn *dbus.Conn) (map[string]string, error) {
	return bus{func() (*dbus.Conn, error) { return conn, nil }}.listed(ctx, "*")
}

// listed is the ActiveState of each loaded unit whose name the glob matches.
func (b bus) listed(ctx context.Context, glob string) (map[string]string, error) {
	var listed []struct {
		Name, Description, Load, Active, Sub, Following string
		Path                                            dbus.ObjectPath
		Job                                             uint32
		JobType                                         string
		JobPath                                         dbus.ObjectPath
	}
	if err := b.call(ctx, Path, Manager+".ListUnitsByPatterns", &listed, []string{}, []string{glob}); err != nil {
		return nil, err
	}
	states := make(map[string]string, len(listed))
	for _, unit := range listed {
		states[unit.Name] = unit.Active
	}
	return states, nil
}

// unitOf is the unit whose properties systemd stated, or an error for one
// stated in a type it does not declare.
func unitOf(stated map[string]dbus.Variant) (host.Unit, error) {
	p := &properties{stated: stated}
	unit := host.Unit{
		ID: read[string](p, "Id"), Description: read[string](p, "Description"),
		LoadState: read[string](p, "LoadState"), ActiveState: read[string](p, "ActiveState"), SubState: read[string](p, "SubState"),
		UnitFileState: read[string](p, "UnitFileState"), Result: read[string](p, "Result"), StatusText: read[string](p, "StatusText"),
		FragmentPath: read[string](p, "FragmentPath"),
		User:         read[string](p, "User"), Activates: read[string](p, "Unit"),
		Requires: read[[]string](p, "Requires"), RequiresMountsFor: read[[]string](p, "RequiresMountsFor"),
		ConditionResult: read[bool](p, "ConditionResult"),
		ExecMainCode:    int(read[int32](p, "ExecMainCode")), ExecMainStatus: int(read[int32](p, "ExecMainStatus")),
		NRestarts:    int(read[uint32](p, "NRestarts")),
		ExecStartPre: p.commands("ExecStartPre"), ExecStart: p.commands("ExecStart"),
		InactiveExit: p.instant("InactiveExitTimestamp"), InactiveEnter: p.instant("InactiveEnterTimestamp"),
		ActiveEnter: p.instant("ActiveEnterTimestamp"), Condition: p.instant("ConditionTimestamp"),
		ExecMainStart: p.instant("ExecMainStartTimestamp"), ExecMainExit: p.instant("ExecMainExitTimestamp"),
		LastTrigger: p.instant("LastTriggerUSec"), NextElapse: p.instant("NextElapseUSecRealtime"),
		ActiveEnterSinceBoot: p.span("ActiveEnterTimestampMonotonic"), NextInUptime: p.span("NextElapseUSecMonotonic"),
	}
	return unit, p.err
}

// properties is what systemd stated of a unit and the first of it that was
// not in its type.
type properties struct {
	stated map[string]dbus.Variant
	err    error
}

// read is a property in systemd's type for it, or zero for one this type of
// unit does not have.
func read[T any](p *properties, name string) T {
	var value T
	variant, stated := p.stated[name]
	if !stated {
		return value
	}
	value, typed := variant.Value().(T)
	if !typed && p.err == nil {
		p.err = fmt.Errorf("systemd states %s as %s", name, variant.Signature())
	}
	return value
}

// micros is a count of microseconds, zero for none: systemd states a time
// that never comes as the largest there is.
func (p *properties) micros(name string) int64 {
	stated := read[uint64](p, name)
	if stated > math.MaxInt64/uint64(time.Microsecond) {
		return 0
	}
	return int64(stated)
}

// instant is a time to the second, as every record states one.
func (p *properties) instant(name string) time.Time {
	micros := p.micros(name)
	if micros == 0 {
		return time.Time{}
	}
	return time.UnixMicro(micros).UTC().Truncate(time.Second)
}

func (p *properties) span(name string) time.Duration {
	return time.Duration(p.micros(name)) * time.Microsecond
}

// commands is the argument list of each command of an Exec property, its type
// a(sasbttttuii): the program, its arguments, then how it last ran.
func (p *properties) commands(name string) [][]string {
	var found [][]string
	for _, command := range read[[][]any](p, name) {
		if len(command) < 2 {
			p.err = fmt.Errorf("systemd states %s with no arguments", name)
			return nil
		}
		argv, typed := command[1].([]string)
		if !typed {
			p.err = fmt.Errorf("systemd states %s's arguments as another type", name)
			return nil
		}
		found = append(found, argv)
	}
	return found
}
