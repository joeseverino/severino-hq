package hostcore

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"
)

// busctl's answers for logind's ScheduledShutdown, as systemd 259 prints them
// with --json=short: nothing scheduled, and `shutdown -r 03:00`.
const (
	nothingScheduled = `{"type":"(st)","data":["",18446744073709551615]}`
	rebootScheduled  = `{"type":"(st)","data":["reboot",1893466800000000]}`
)

var (
	written = time.Date(2029, 12, 31, 18, 4, 5, 0, time.UTC)
	readNow = time.Date(2030, 1, 1, 6, 0, 0, 0, time.FixedZone("example", 3600))
)

// A flag as update-notifier leaves one after a kernel and a library each asked
// for a restart, the kernel twice, is since when and for which packages. A
// birth the filesystem does not tell leaves since empty, and a shutdown is
// logind's only when it will run.
func TestAReadingIsWhatTheFlagAndLogindSay(t *testing.T) {
	flag := filepath.Join(t.TempDir(), "reboot-required")
	for path, holds := range map[string]string{flag: "*** System restart required ***\n", flag + ".pkgs": "linux-image-example\nlibc6\nlinux-image-example\n"} {
		if err := os.WriteFile(path, []byte(holds), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	waiting := RebootReading{ReadAt: "2030-01-01T05:00:00Z", Pending: true, Since: "2029-12-31T18:04:05Z", Packages: []string{"linux-image-example", "libc6"}}
	scheduled, unborn := waiting, waiting
	scheduled.ScheduledAction, scheduled.ScheduledAt, unborn.Since = "reboot", "2030-01-01T03:00:00Z", ""
	for _, c := range []struct {
		name, flag, logind string
		born               error
		want               RebootReading
	}{
		{"a flag", flag, nothingScheduled, nil, waiting},
		{"a flag and a restart scheduled", flag, rebootScheduled, nil, scheduled},
		{"a flag with no birth", flag, nothingScheduled, errors.New("no birth time"), unborn},
		{"no flag", flag + ".absent", nothingScheduled, nil, RebootReading{ReadAt: waiting.ReadAt, Packages: []string{}}},
		{"a dry run", flag, `{"type":"(st)","data":["dry-reboot",1893466800000000]}`, nil, waiting},
		{"a shutdown with no time", flag, `{"type":"(st)","data":["reboot",0]}`, nil, waiting},
		// A flag root could not tell is there, or logind's silence, is no
		// reading: an empty one would say nothing waits.
		{"logind did not answer", flag, "", nil, RebootReading{}},
		{"not the property", flag, `{"type":"s","data":"reboot"}`, nil, RebootReading{}},
		{"a directory at the flag", filepath.Dir(flag), nothingScheduled, nil, RebootReading{}},
	} {
		got, err := ReadReboot(c.flag, func(string) (time.Time, error) { return written, c.born }, []byte(c.logind), readNow)
		if !reflect.DeepEqual(got, c.want) || (err != nil) != (c.want.ReadAt == "") {
			t.Errorf("%s reads as %+v, %v; want %+v", c.name, got, err, c.want)
		}
	}
}
