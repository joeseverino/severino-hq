package host

import (
	"bytes"
	"encoding/base64"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/sealing"
)

// seeds is every seed in the launch's sealing directory, by name.
func (l *launch) seeds(t *testing.T) map[string][]byte {
	t.Helper()
	names, err := filepath.Glob(filepath.Join(l.controller.Seal, "*.seed"))
	if err != nil {
		t.Fatal(err)
	}
	seeds := map[string][]byte{}
	for _, name := range names {
		data, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		seeds[filepath.Base(name)] = data
	}
	return seeds
}

func TestAPassMakesOneSealingKeyAndNeverReplacesIt(t *testing.T) {
	l := newLaunch(t)

	l.run(t, Probe)
	first := l.seeds(t)
	if len(first) != 1 {
		t.Fatalf("a first pass made %d seeds", len(first))
	}
	var key sealing.Key
	for name, seed := range first {
		var err error
		if key, err = sealing.NewKey(seed); err != nil {
			t.Fatal(err)
		}
		if name != key.ID+".seed" {
			t.Errorf("the seed of key %s is named %s", key.ID, name)
		}
		if info, _ := os.Stat(filepath.Join(l.controller.Seal, name)); info.Mode().Perm() != 0o400 {
			t.Errorf("the seed is %v", info.Mode().Perm())
		}
	}
	public := func() []byte {
		data, err := os.ReadFile(l.controller.SealPublic)
		if err != nil {
			t.Fatal(err)
		}
		decoded, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(data)))
		if err != nil {
			t.Fatal(err)
		}
		return decoded
	}
	if got := public(); !bytes.Equal(got, key.PublicKey()) || len(got) != sealing.PublicKeySize {
		t.Errorf("the published key (%d bytes) is not the seed's", len(got))
	}

	// A public key gone or changed is put back as the seed's; the seed stays.
	put(t, l.controller.SealPublic, "a key of someone else's\n")
	l.run(t, Apply)
	if !bytes.Equal(public(), key.PublicKey()) {
		t.Error("a changed public key was left in place")
	}
	if err := os.Remove(l.controller.SealPublic); err != nil {
		t.Fatal(err)
	}
	l.run(t, Probe)
	if !bytes.Equal(public(), key.PublicKey()) {
		t.Error("a missing public key was not written again")
	}
	if again := l.seeds(t); len(again) != 1 || !bytes.Equal(again[key.ID+".seed"], first[key.ID+".seed"]) {
		t.Error("a later pass replaced the seed")
	}
}

func TestASecondSeedStopsThePassRatherThanChoosing(t *testing.T) {
	l := newLaunch(t)
	l.run(t, Probe)
	if err := os.WriteFile(filepath.Join(l.controller.Seal, "00000000.seed"), bytes.Repeat([]byte{1}, sealing.SeedSize), 0o400); err != nil {
		t.Fatal(err)
	}
	before, _ := os.ReadFile(l.controller.SealPublic)

	if err := l.controller.Run(t.Context(), Probe); err == nil {
		t.Fatal("a pass ran with two seeds to choose between")
	}
	if after, _ := os.ReadFile(l.controller.SealPublic); !bytes.Equal(before, after) {
		t.Error("the public key changed while the seeds were in doubt")
	}
}

// What cannot be read may hold the key every sealed value needs, so no other is
// made.
func TestASealDirectoryThatCannotBeReadIsNotOneWithNoKey(t *testing.T) {
	f := newFakeHost(t)
	if err := errors.Join(os.Remove(f.machine.Seal), os.WriteFile(f.machine.Seal, nil, 0o600)); err != nil {
		t.Fatal(err)
	}
	if _, _, err := heldSeed(f.machine.Seal); err == nil {
		t.Error("a directory that cannot be read is taken for one that holds no key")
	}
}

func TestHQIsGivenOnlyRootsPublicKey(t *testing.T) {
	uid := os.Getuid()
	for _, test := range []struct {
		name  string
		plant func(t *testing.T, path string)
		bound bool
	}{
		{"absent", func(*testing.T, string) {}, false},
		{"root's", func(t *testing.T, path string) { writeKey(t, path, 0o644) }, true},
		{"writable by others", func(t *testing.T, path string) { writeKey(t, path, 0o666) }, false},
		{"in a directory others can write", func(t *testing.T, path string) {
			writeKey(t, path, 0o644)
			if err := os.Chmod(filepath.Dir(path), 0o777); err != nil {
				t.Fatal(err)
			}
		}, false},
		{"a directory at the name", func(t *testing.T, path string) {
			if err := os.MkdirAll(path, 0o755); err != nil {
				t.Fatal(err)
			}
		}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "seal", "public.key")
			if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
				t.Fatal(err)
			}
			test.plant(t, path)
			runner := &WebRunner{SealPublic: path, RootUID: uid}
			if got := runner.sealPublic(); got != test.bound {
				t.Errorf("a key %s is bound: %v", test.name, got)
			}
			if bound := (&WebRunner{SealPublic: path, RootUID: uid + 1}).sealPublic(); bound {
				t.Error("a key another account owns is bound")
			}
		})
	}
}

func writeKey(t *testing.T, path string, mode os.FileMode) {
	t.Helper()
	put(t, path, "a key\n")
	if err := os.Chmod(path, mode); err != nil {
		t.Fatal(err)
	}
}
