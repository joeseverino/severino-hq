package runtime

import (
	"os"
	"path/filepath"
	"testing"
)

// HQ rings by replacing the doorbell (cadence._touch): a file made beside it
// and renamed over it. That rename is a ring; an ended watch hears nothing.
func TestAReplacedDoorbellRings(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "controller-doorbell")
	rings, err := Rings(t.Context(), path)
	if err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(dir, ".marker-example")
	if err := os.WriteFile(marker, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(marker, path); err != nil {
		t.Fatal(err)
	}
	<-rings
}
