package systemd

import (
	"math"
	"reflect"
	"testing"
	"time"

	"github.com/godbus/dbus/v5"

	"github.com/joeseverino/severino-hq/controller/host"
)

// execCommand is one a(sasbttttuii) value, as the bus client decodes it.
func execCommand(argv ...string) []any {
	return []any{argv[0], argv, false, uint64(0), uint64(0), uint64(0), uint64(0), uint32(0), int32(0), int32(0)}
}

// Each property is read in the type systemd 257 declares for it, an instant
// to the second and an argument with a space in it whole. One this type of
// unit does not have is zero, as a time that never comes is.
func TestAUnitIsReadInSystemdsTypes(t *testing.T) {
	unit, err := unitOf(map[string]dbus.Variant{
		"Id":                            dbus.MakeVariant("example.service"),
		"FragmentPath":                  dbus.MakeVariant("/etc/systemd/system/example.service"),
		"LoadState":                     dbus.MakeVariant("loaded"),
		"Requires":                      dbus.MakeVariant([]string{"sysinit.target"}),
		"RequiresMountsFor":             dbus.MakeVariant([]string{"/srv/example disk"}),
		"ConditionResult":               dbus.MakeVariant(true),
		"ExecMainStatus":                dbus.MakeVariant(int32(4)),
		"NRestarts":                     dbus.MakeVariant(uint32(12)),
		"ExecStart":                     dbus.MakeVariantWithSignature([][]any{execCommand("/usr/bin/docker", "start", "example one")}, dbus.ParseSignatureMust("a(sasbttttuii)")),
		"ActiveEnterTimestamp":          dbus.MakeVariant(uint64(1767323000500000)),
		"ActiveEnterTimestampMonotonic": dbus.MakeVariant(uint64(60000000)),
		"InactiveExitTimestamp":         dbus.MakeVariant(uint64(0)),
		"NextElapseUSecRealtime":        dbus.MakeVariant(uint64(math.MaxUint64)),
		"NextElapseUSecMonotonic":       dbus.MakeVariant(uint64(math.MaxUint64)),
		"Environment":                   dbus.MakeVariant([]string{"EXAMPLE_TOKEN=sentinel-value"}),
	})
	want := host.Unit{
		ID: "example.service", FragmentPath: "/etc/systemd/system/example.service", LoadState: "loaded", Requires: []string{"sysinit.target"}, RequiresMountsFor: []string{"/srv/example disk"},
		ConditionResult: true, ExecMainStatus: 4, NRestarts: 12, ExecStart: [][]string{{"/usr/bin/docker", "start", "example one"}},
		ActiveEnter: time.Unix(1767323000, 0).UTC(), ActiveEnterSinceBoot: time.Minute,
	}
	if err != nil || !reflect.DeepEqual(unit, want) {
		t.Errorf("read %+v (%v), want %+v", unit, err, want)
	}
}

// A property in another type is refused, never read as nothing.
func TestAPropertyInAnotherTypeIsRefused(t *testing.T) {
	for name, stated := range map[string]dbus.Variant{
		"NRestarts":       dbus.MakeVariant("12"),
		"ConditionResult": dbus.MakeVariant("yes"),
		"Requires":        dbus.MakeVariant("sysinit.target"),
		"ExecStart":       dbus.MakeVariant([][]any{{"/usr/bin/docker"}}),
	} {
		if unit, err := unitOf(map[string]dbus.Variant{name: stated}); err == nil {
			t.Errorf("%s: read %+v", name, unit)
		}
	}
}
