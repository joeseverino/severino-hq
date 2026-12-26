package host

import (
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

const digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// The boot drill holds that the healthcheck asks the probe; this, how often.
func TestTheHealthcheckRunsAsOftenAsItsAnswerIsRead(t *testing.T) {
	if check := text(filepath.Join("..", "..", "Dockerfile")); !strings.Contains(check, "\nHEALTHCHECK --interval="+HealthEvery.String()+" ") {
		t.Errorf("the image's HEALTHCHECK does not run every %s", HealthEvery)
	}
}

// A container is always told what holds its client key, and lent its own
// signer directory alone, never another caller's or the TPM. One told
// nothing is told an empty value, which it refuses, so it never takes a key
// file for an absent answer; one whose directory is not there yet is told
// the socket all the same, so it says the signer is away.
func TestAContainerIsToldWhatHoldsItsKeyAndReachesOnlyItsOwnSignerSocket(t *testing.T) {
	mine := filepath.Join(t.TempDir(), "web")
	inFile, inTPM := ClientKeyOf(Config{}, SignWebDir), ClientKeyOf(Config{Signer: &SignerConfig{}}, mine)
	const socket = ClientKeyInTPM + SignSocketTarget + "/" + SignSocketName
	const signs = "signs with a key in "
	plain := slices.DeleteFunc(granted(Web{Image: next}.Args()), func(given string) bool { return given == signs })
	holds := func(when string, key ClientKey, told string, lent ...string) {
		t.Helper()
		if got, want := granted(Web{Image: next, ClientKey: key}.Args()), slices.Sorted(slices.Values(append(append(lent, signs+told), plain...))); !slices.Equal(got, want) {
			t.Errorf("%s, the web is given %q, want %q", when, got, want)
		}
	}
	holds("told nothing", ClientKey{}, "")
	holds("on a host that names no signer", inFile, ClientKeyInFile)
	holds("with no signer directory yet", inTPM, socket)
	if err := os.Mkdir(mine, 0o750); err != nil {
		t.Fatal(err)
	}
	// The directory's group is the one its socket admits, so the container
	// is given that group and no other; one root's group owns is no caller's.
	if err := os.Chown(mine, -1, 0); err == nil {
		holds("with root's group on its directory", inTPM, socket)
	}
	group := os.Getgid()
	if group == 0 {
		group = 4242
	}
	if err := os.Chown(mine, -1, group); err != nil {
		t.Fatal(err)
	}
	holds("with its signer there", inTPM, socket, "reads "+SignSocketTarget+" of "+mine, fmt.Sprintf("group-add %d", group))
}

func TestOnlyADigestPinnedImageIsRun(t *testing.T) {
	for ref, runs := range map[string]bool{
		"ghcr.io/example/hq@" + digest:                   true,
		"ghcr.io/example/hq/composition:fp-1@" + digest:  true,
		"localhost:5000/hq@" + digest:                    true,
		"ghcr.io/example/hq:latest":                      false,
		"ghcr.io/example/hq@sha256:short":                false,
		"ghcr.io/example/hq@" + digest + " --privileged": false,
		"--privileged":                                   false,
		"":                                               false,
	} {
		if _, err := Pinned(ref); (err == nil) != runs {
			t.Errorf("%q: %v", ref, err)
		}
	}
}

func TestTheRenderedEnvironmentIsTheRenderersFile(t *testing.T) {
	uid := os.Getuid()
	for name, c := range map[string]struct {
		change  func(dir, file string) error
		uid     int
		refused bool
	}{
		"the rendered file":            {func(string, string) error { return nil }, uid, false},
		"no directory":                 {func(dir, _ string) error { return os.RemoveAll(dir) }, uid, true},
		"no file":                      {func(_, file string) error { return os.Remove(file) }, uid, true},
		"another account's":            {func(string, string) error { return nil }, uid + 1, true},
		"a file with a second name":    {func(dir, file string) error { return os.Link(file, filepath.Join(dir, "second")) }, uid, true},
		"a directory others can enter": {func(dir, _ string) error { return os.Chmod(dir, 0o755) }, uid, true},
		// What docker leaves at a missing bind source.
		"a directory at the file's name": {func(_, file string) error {
			_ = os.Remove(file)
			return os.Mkdir(file, 0o755)
		}, uid, true},
	} {
		dir := filepath.Join(t.TempDir(), "web")
		file := filepath.Join(dir, hostcore.AppEnvName)
		if err := os.Mkdir(dir, 0o700); err != nil {
			t.Fatal(err)
		}
		put(t, file, "A=1\n")
		if err := c.change(dir, file); err != nil {
			t.Fatal(err)
		}
		if err := Rendered(dir, uid, c.uid); (err != nil) != c.refused {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// A drill may shorten the start period, and nothing may lengthen it past
// what the unit's start timeout allows.
func TestOnlyAShorterHealthStartPeriodIsTaken(t *testing.T) {
	for given, want := range map[string]string{"": HealthStartPeriod.String(), "20s": "20s", "2m": "", "0s": "", "-5s": "", "soon": ""} {
		period, err := StartPeriod(given)
		if (err == nil) != (want != "") {
			t.Errorf("%q: %v", given, err)
		}
		if got := value(Web{Image: next, StartPeriod: period}.Args(), "--health-start-period"); err == nil && got != want {
			t.Errorf("%q: the container is given %s, want %s", given, got, want)
		}
	}
}
