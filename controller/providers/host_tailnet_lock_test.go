package providers

import (
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// lockStatus is the daemon's lock status as its local API answers it
// (ipnstate.TailnetLockStatus at v1.104.7), with invented keys and names.
const lockStatus = `{
  "Enabled": true,
  "Head": null,
  "PublicKey": "nlpub:0000000000000000000000000000000000000000000000000000000000000001",
  "NodeKeySigned": true,
  "TrustedKeys": [
    {"Kind": "25519", "Key": "nlpub:0f4e1c9a2b7d3e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7", "Metadata": null, "Votes": 1},
    {"Kind": "25519", "Key": "nlpub:AB00000000000000000000000000000000000000000000000000000000000003", "Metadata": {"added-by": "example"}, "Votes": 2}
  ],
  "VisiblePeers": [],
  "FilteredPeers": [
    {"Name": "phone.example.ts.net.", "ID": 2, "StableID": "nexample2"},
    {"Name": "", "ID": 1, "StableID": "nexample1"}
  ],
  "StateID": 1
}`

func writeLockStatus(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "tailnet-lock.json")
	if err := os.WriteFile(path, []byte(body), 0o400); err != nil {
		t.Fatal(err)
	}
	return path
}

func lockInventory(t *testing.T, path string) runtime.KindReport {
	t.Helper()
	kind := runtime.ResourceKindHostTailnetLock
	declared := runtime.ControllerRegistry{Observations: map[string]string{string(kind): "host"}}
	controller := &Controller{Registry: New(runtime.Environment{TailnetLock: path}, supplied(), &fakeHTTP{}), Declared: declared}
	inventory, err := controller.Inventory(t.Context(), runtime.SweepRead{Kinds: []runtime.ResourceKind{kind}})
	if err != nil {
		t.Fatal(err)
	}
	return inventory[string(kind)]
}

func TestTheLockIsReadFromTheDaemonsStatus(t *testing.T) {
	report := lockInventory(t, writeLockStatus(t, lockStatus))
	if !report.OK || len(report.Records) != 1 {
		t.Fatalf("%+v", report)
	}
	lock, ok := report.Records[0].(runtime.HostTailnetLockRecord)
	if !ok {
		t.Fatalf("record is %T", report.Records[0])
	}
	if !lock.Enabled || !lock.NodeKeySigned {
		t.Errorf("read %+v", lock)
	}
	// Each key in the form the lock commands take, which is the form the
	// device reading carries too, so the two join by equality.
	want := []runtime.TailnetLockSigner{
		{Key: "tlpub:0f4e1c9a2b7d3e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7", Kind: "25519", Votes: 1},
		{
			Key: "tlpub:ab00000000000000000000000000000000000000000000000000000000000003", Kind: "25519", Votes: 2,
			Metadata: map[string]string{"added-by": "example"},
		},
	}
	if len(lock.Signers) != len(want) {
		t.Fatalf("signers %+v", lock.Signers)
	}
	for i, signer := range lock.Signers {
		if signer.Key != want[i].Key || signer.Kind != want[i].Kind || signer.Votes != want[i].Votes ||
			!maps.Equal(signer.Metadata, want[i].Metadata) {
			t.Errorf("signer %d is %+v, want %+v", i, signer, want[i])
		}
	}
	if !slices.Equal(lock.LockedOut, []string{"nexample1", "phone.example.ts.net."}) {
		t.Errorf("locked out %v", lock.LockedOut)
	}
}

// A run the launcher named the reading for, but could not take it, fails the
// read and says why: HQ keeps the last good reading beside the reason. A run
// with nothing named has no source for the kind at all. Neither produces an
// empty lock.
func TestALockNotTakenIsNeverAnEmptyReading(t *testing.T) {
	missing := lockInventory(t, filepath.Join(t.TempDir(), "tailnet-lock.json"))
	if missing.OK || len(missing.Records) != 0 || missing.Error == "" {
		t.Errorf("a lock status the launcher could not take: %+v", missing)
	}
	unreadable := lockInventory(t, writeLockStatus(t, "not json"))
	if unreadable.OK || len(unreadable.Records) != 0 || unreadable.Error == "" {
		t.Errorf("a lock status that is not status: %+v", unreadable)
	}
	oversized := lockInventory(t, writeLockStatus(t, strings.Repeat(" ", tailnetLockMaxBytes+1)))
	if oversized.OK || !strings.Contains(oversized.Error, "larger than one can be") {
		t.Errorf("a lock status past its bound: %+v", oversized)
	}
	unnamed := lockInventory(t, "")
	if !unnamed.Unconnected || len(unnamed.Records) != 0 {
		t.Errorf("a run handed no lock status: %+v", unnamed)
	}
}
