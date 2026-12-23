package atomicfile

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"testing"
)

// holds is that path reads as want and is all its directory holds, so a test
// sees no temporary file was left.
func holds(t *testing.T, path, want string) {
	t.Helper()
	entries, err := os.ReadDir(filepath.Dir(path))
	data, unread := os.ReadFile(path)
	if err != nil || unread != nil || len(entries) != 1 || string(data) != want {
		t.Fatalf("%s holds %q (%v) beside %v (%v), want %q alone", path, data, unread, entries, err, want)
	}
}

// staged is a file for path with half written to it.
func staged(t *testing.T, path string, mode os.FileMode) *File {
	t.Helper()
	file, err := Create(path, mode)
	if err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(file.Temporary())
	if err != nil || info.Mode().Perm() != mode {
		t.Fatalf("mode %v (%v) before anything is written, want %v", info.Mode(), err, mode)
	}
	if _, err := file.WriteString("half"); err != nil {
		t.Fatal(err)
	}
	return file
}

func TestAFileIsReplacedWholeOrLeftAsItWas(t *testing.T) {
	path := filepath.Join(t.TempDir(), "unit")
	for _, write := range []struct {
		data string
		mode os.FileMode
	}{{"old", 0o644}, {"new", 0o400}} {
		if err := WriteFile(path, []byte(write.data), write.mode); err != nil {
			t.Fatal(err)
		}
		if info, err := os.Stat(path); err != nil || info.Mode().Perm() != write.mode {
			t.Fatalf("mode %v (%v), want %v", info.Mode(), err, write.mode)
		}
		holds(t, path, write.data)
	}
	file := staged(t, path, 0o600)
	file.Discard()
	holds(t, path, "new")
	if err := file.Replace(); err == nil {
		t.Fatal("a discarded file was put in place")
	}
}

func TestLinkRefusesADestinationThatExists(t *testing.T) {
	path := filepath.Join(t.TempDir(), "seed")
	if err := staged(t, path, 0o400).Link(); err != nil {
		t.Fatal(err)
	}
	holds(t, path, "half")
	file := staged(t, path, 0o400)
	if _, err := file.WriteString(" again"); err != nil {
		t.Fatal(err)
	}
	if err := file.Link(); !errors.Is(err, fs.ErrExist) {
		t.Fatalf("Link over a file: %v, want it to exist", err)
	}
	holds(t, path, "half")
}

func TestWriteFileInStaysBeneathItsRoot(t *testing.T) {
	outside := t.TempDir()
	dir := filepath.Join(outside, "root")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	if err := WriteFileIn(root, "../escaped", []byte("x"), 0o600); err == nil {
		t.Fatal("a name outside the root was written")
	}
	if err := os.Symlink(outside, filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}
	if err := WriteFileIn(root, "link/escaped", []byte("x"), 0o600); err == nil {
		t.Fatal("a link out of the root was followed")
	}
	if err := WriteFileIn(root, "status", []byte("ok"), 0o644); err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(filepath.Join(dir, "status")); string(data) != "ok" {
		t.Fatalf("holds %q", data)
	}
	if _, err := os.Stat(filepath.Join(outside, "escaped")); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("wrote outside the root: %v", err)
	}
}
