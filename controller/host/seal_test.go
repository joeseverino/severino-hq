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

// What else is not root's own file there is ownfile's to refuse.
func TestHQIsGivenOnlyThePublicKeyNoOtherAccountCanChoose(t *testing.T) {
	for name, c := range map[string]struct {
		dir, file os.FileMode
		bound     bool
	}{
		"root's alone":                    {0o755, 0o644, true},
		"a file others can write":         {0o755, 0o666, false},
		"in a directory others can write": {0o777, 0o644, false},
	} {
		path := filepath.Join(t.TempDir(), "seal", "public.key")
		key, err := sealing.NewKey(make([]byte, sealing.SeedSize))
		if err := errors.Join(err, os.Mkdir(filepath.Dir(path), 0o755), (&Machine{SealPublic: path}).publishSealKey(key)); err != nil {
			t.Fatal(err)
		}
		if err := errors.Join(os.Chmod(path, c.file), os.Chmod(filepath.Dir(path), c.dir)); err != nil {
			t.Fatal(err)
		}
		if got := (&WebRunner{SealPublic: path, RootUID: os.Getuid()}).sealPublic(); (got == nil) != c.bound {
			t.Errorf("a key %s: %v", name, got)
		}
		if (&WebRunner{SealPublic: path, RootUID: os.Getuid() + 1}).sealPublic() == nil {
			t.Errorf("a key %s of another account's is bound", name)
		}
	}
}
