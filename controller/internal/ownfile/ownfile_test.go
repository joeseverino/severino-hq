package ownfile

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
)

// Only one plain file of the account's own is read, whole and within its
// bound: a caller has no other check on what it reads across a boundary.
func TestOnlyTheAccountsOwnPlainFileIsRead(t *testing.T) {
	const name, body, closed = "own", "its content", 0o022
	uid := os.Getuid()
	replaced := func(with func(path string) error) func(string) error {
		return func(path string) error { return errors.Join(os.Rename(path, path+".moved"), with(path)) }
	}
	for why, c := range map[string]struct {
		change func(path string) error
		name   string
		uid    int
		read   bool
	}{
		"its own":           {read: true},
		"readable by all":   {change: func(path string) error { return os.Chmod(path, 0o444) }, read: true},
		"another account's": {uid: 1},
		"writable by group": {change: func(path string) error { return os.Chmod(path, 0o420) }},
		"writable by all":   {change: func(path string) error { return os.Chmod(path, 0o602) }},
		"a second name":     {change: func(path string) error { return os.Link(path, path+".too") }},
		"a link beside it":  {change: replaced(func(path string) error { return os.Symlink(name+".moved", path) })},
		"a link out":        {change: replaced(func(path string) error { return os.Symlink(path+".moved", path) })},
		"a dangling link":   {change: replaced(func(path string) error { return os.Symlink("nowhere", path) })},
		"a directory":       {change: replaced(func(path string) error { return os.Mkdir(path, 0o700) })},
		"an unwritten pipe": {change: replaced(func(path string) error { return syscall.Mkfifo(path, 0o600) })},
		"past its bound":    {change: func(path string) error { return os.WriteFile(path, []byte(body+"."), 0o600) }},
		"above the root":    {name: "../outside"},
		"an absolute path":  {name: "/etc/hosts"},
	} {
		t.Run(why, func(t *testing.T) {
			dir := filepath.Join(t.TempDir(), "root")
			path := filepath.Join(dir, name)
			if err := errors.Join(os.Mkdir(dir, 0o700), os.WriteFile(path, []byte(body), 0o600), os.WriteFile(filepath.Join(dir, "..", "outside"), nil, 0o600)); err != nil {
				t.Fatal(err)
			}
			if c.change != nil {
				if err := c.change(path); err != nil {
					t.Fatal(err)
				}
			}
			if c.name != "" {
				root, err := os.OpenRoot(dir)
				if err != nil {
					t.Fatal(err)
				}
				defer root.Close()
				if _, _, err := Open(root, c.name, uid, closed); err == nil {
					t.Error("it was opened")
				}
				return
			}
			got, err := Read(path, uid+c.uid, closed, len(body))
			if (err == nil) != c.read || c.read != (string(got) == body) || err != nil && strings.Contains(err.Error(), body) {
				t.Errorf("read %q: %v", got, err)
			}
		})
	}
	// A caller tells nothing there from something it may not read.
	if _, err := Read(filepath.Join(t.TempDir(), name), uid, closed, len(body)); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("nothing at the name is %v", err)
	}
}
