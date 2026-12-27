package install

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func tmpfs(string) error { return nil }

// layout is a host's directories under a temporary root, owned by this account.
func layout(t *testing.T) Layout {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	found := Layout{RuntimeDir: filepath.Join(root, "runtime"),
		RootUID: os.Getuid(), RootGID: os.Getgid(), WebUID: os.Getuid(), WebGID: os.Getgid()}
	found.WebDir = filepath.Join(found.RuntimeDir, "web")
	if err := os.Mkdir(found.RuntimeDir, 0o700); err != nil {
		t.Fatal(err)
	}
	return found
}

// must ends a test whose own arranging failed.
func must(t *testing.T, errs ...error) {
	t.Helper()
	if err := errors.Join(errs...); err != nil {
		t.Fatal(err)
	}
}

// file leaves a file of this account's at a path.
func file(t *testing.T, path, body string, mode os.FileMode) {
	t.Helper()
	must(t, os.WriteFile(path, []byte(body), mode), os.Chmod(path, mode))
}

func open(t *testing.T) *Tree {
	t.Helper()
	tree, err := Open(layout(t), tmpfs)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(tree.Close)
	return tree
}

func read(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

// Each directory is the renderer's own, private, real and in memory, or
// nothing is made in it, and nothing a link stands for is changed.
func TestAnUnsafeDirectoryIsRefusedAsItIsFound(t *testing.T) {
	disk := Refuse("Controller secret directory must be on tmpfs.")
	linked := func(place func(*Layout) *string) func(*testing.T, *Layout, string) {
		return func(t *testing.T, l *Layout, elsewhere string) {
			os.Remove(*place(l))
			must(t, os.Symlink(elsewhere, *place(l)))
		}
	}
	runtime := func(l *Layout) *string { return &l.RuntimeDir }
	web := func(l *Layout) *string { return &l.WebDir }
	mode := func(mode os.FileMode) func(*testing.T, *Layout, string) {
		return func(t *testing.T, l *Layout, _ string) { must(t, os.Chmod(l.RuntimeDir, mode)) }
	}
	for name, c := range map[string]struct {
		change func(*testing.T, *Layout, string)
		// disk is the directory the mount table says is no protected memory.
		disk func(*Layout) *string
		// asked is each directory whose mount is read before the refusal.
		asked []func(*Layout) *string
	}{
		"open to the group":   {change: mode(0o750)},
		"open to everyone":    {change: mode(0o755)},
		"closed to its owner": {change: mode(0o500)},
		"another owner":       {change: func(_ *testing.T, l *Layout, _ string) { l.RootUID++ }},
		"missing":             {change: func(t *testing.T, l *Layout, _ string) { must(t, os.Remove(l.RuntimeDir)) }},
		"a file": {change: func(t *testing.T, l *Layout, _ string) {
			must(t, os.Remove(l.RuntimeDir))
			file(t, l.RuntimeDir, "", 0o600)
		}},
		"a link": {change: linked(runtime)},
		"reached through a link": {change: func(t *testing.T, l *Layout, _ string) {
			parent := filepath.Dir(l.RuntimeDir)
			must(t, os.Symlink(parent, parent+"-link"))
			l.RuntimeDir = filepath.Join(parent+"-link", "runtime")
			l.WebDir = filepath.Join(l.RuntimeDir, "web")
		}},
		"a web directory that is a link": {change: linked(web), asked: []func(*Layout) *string{runtime}},
		"a runtime directory on a disk":  {disk: runtime, asked: []func(*Layout) *string{runtime}},
		"a web directory on a disk": {
			change: func(_ *testing.T, l *Layout, _ string) {
				l.WebDir = filepath.Join(filepath.Dir(l.RuntimeDir), "web-on-disk")
			}, disk: web, asked: []func(*Layout) *string{runtime, web},
		},
	} {
		t.Run(name, func(t *testing.T) {
			found := layout(t)
			elsewhere := found.RuntimeDir + "-elsewhere"
			must(t, os.Mkdir(elsewhere, 0o700), os.Chmod(elsewhere, 0o711))
			if c.change != nil {
				c.change(t, &found, elsewhere)
			}
			var asked, want []string
			tree, err := Open(found, func(dir string) error {
				asked = append(asked, dir)
				if c.disk != nil && dir == *c.disk(&found) {
					return disk
				}
				return nil
			})
			if !errors.Is(err, ErrHost) {
				tree.Close()
				t.Fatalf("accepted: %v", err)
			}
			for _, dir := range c.asked {
				want = append(want, *dir(&found))
			}
			if c.asked != nil && !slices.Equal(asked, want) {
				t.Errorf("the mounts of %v were read, wanted %v", asked, want)
			}
			if _, err := os.Lstat(filepath.Join(found.RuntimeDir, "web")); err == nil && name == "a runtime directory on a disk" {
				t.Error("the web directory was made on a refused mount")
			}
			if info, _ := os.Stat(elsewhere); info.Mode().Perm() != 0o711 {
				t.Errorf("a link's target was changed to mode %o", info.Mode().Perm())
			}
		})
	}
}

// What else is not the renderer's own file is ownfile's to refuse: here, that
// nothing is written through it, and that another mode is not its own file.
func TestAnotherFileAtTheNameIsNeverWrittenThrough(t *testing.T) {
	tree := open(t)
	system, linked := filepath.Join(tree.Layout.RuntimeDir, "system-file"), filepath.Join(tree.Layout.WebDir, "linked")
	file(t, system, "system", 0o400)
	must(t, os.Link(system, linked))
	changed, err := InPlace(tree.Web(), "linked", []byte("S=1\n"), os.Getuid(), os.Getgid(), 0o400)
	if data := read(t, system); changed || !errors.Is(err, ErrHost) || data != "system" {
		t.Errorf("wrote %q through a second name: %v", data, err)
	}
	must(t, os.Remove(linked))
	if data, ok := Read(tree.Runtime(), "system-file", os.Getuid(), 0o600); ok {
		t.Errorf("read %q, of another mode", data)
	}
	// A link in place of the identity directory is refused, not followed.
	must(t, os.Symlink(tree.Layout.WebDir, filepath.Join(tree.Layout.RuntimeDir, SSHDirName)))
	if err := tree.EnsureSSHDir(); !errors.Is(err, ErrHost) {
		t.Errorf("a linked identity directory was accepted: %v", err)
	}
}

// A lock is taken in the directory that was checked. Another put in its place
// is the host's fault, never a second renderer.
func TestALockInADirectoryThatWasSwappedIsRefused(t *testing.T) {
	tree := open(t)
	runtime := tree.Layout.RuntimeDir
	must(t, os.Rename(runtime, runtime+".checked"), os.Mkdir(runtime, 0o700))
	for name, take := range map[string]func(context.Context) (func(), error){"the run's": tree.Lock, "the launchers'": tree.LockSSH} {
		if _, err := take(t.Context()); !errors.Is(err, ErrHost) {
			t.Errorf("%s lock was taken in another directory: %v", name, err)
		}
	}
}

func TestStagingIsPrivateAndOnlyItsOwnIsRemoved(t *testing.T) {
	tree := open(t)
	runtime, uid, gid := tree.Layout.RuntimeDir, os.Getuid(), os.Getgid()
	abandoned, launcher := filepath.Join(runtime, ".refresh.abandoned"), filepath.Join(runtime, "run.launcher")
	// A directory a killed run left, and a launcher's run directory beside it.
	must(t, os.MkdirAll(filepath.Join(abandoned, "ssh"), 0o700), os.Mkdir(launcher, 0o700))
	file(t, filepath.Join(abandoned, "ssh", "edge"), "old key", 0o400)
	// The run's own lock is not staging: taking a stage leaves it held.
	unlock, err := tree.Lock(t.Context())
	must(t, err)
	stage, err := tree.NewStage()
	must(t, err)
	if _, err := os.Lstat(launcher); err != nil {
		t.Error("the launcher's run directory was removed")
	}
	entries, _ := filepath.Glob(filepath.Join(runtime, ".refresh.*"))
	if len(entries) != 1 || entries[0] == abandoned {
		t.Fatalf("staging directories: %v", entries)
	}
	if info, _ := os.Stat(entries[0]); info.Mode().Perm() != 0o700 {
		t.Errorf("staging mode %o", info.Mode().Perm())
	}
	second, err := Open(tree.Layout, tmpfs)
	must(t, err)
	defer second.Close()
	if _, err := second.Lock(t.Context()); !errors.Is(err, ErrBusy) {
		t.Errorf("staging removed the held lock: %v", err)
	}
	unlock()
	must(t, stage.Write("connections", []byte("{}"), uid, gid, 0o400))
	if err := stage.Write("connections", []byte("{}"), uid, gid, 0o400); !errors.Is(err, ErrHost) {
		t.Error("a staged file was overwritten")
	}
	if err := stage.Write("../escaped", []byte("{}"), uid, gid, 0o400); err == nil {
		t.Error("a staged write left the staging directory")
	}
	stage.Close()
	if entries, _ := filepath.Glob(filepath.Join(runtime, ".refresh.*")); len(entries) != 0 {
		t.Errorf("staging was left behind: %v", entries)
	}
}

const (
	secretMount = "/run/severino-hq-secrets"
	diskRoot    = "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw,errors=remount-ro\n"
	swappable   = "25 22 0:23 / /run rw,nosuid,nodev shared:5 - tmpfs tmpfs rw,size=800000k,mode=755\n"
	ownMount    = "90 25 0:50 / /run/severino-hq-secrets rw,nosuid,nodev,noexec,relatime shared:40 - tmpfs tmpfs rw,size=16384k,mode=700,noswap\n"
	on          = "90 25 0:50 / /run/severino-hq-secrets rw - "
)

// protected and unprotected are the mount tables a secret may and may not be
// kept under.
var (
	protected = map[string]string{
		"a mount of its own with noswap":    diskRoot + swappable + ownMount,
		"noswap on the mount it lies under": diskRoot + "25 22 0:23 / /run rw - tmpfs tmpfs rw,noswap\n",
		"an escaped mount point":            diskRoot + "90 25 0:50 / /run/severino\\055hq\\055secrets rw - tmpfs tmpfs rw,noswap\n",
		"optional fields before the dash":   diskRoot + "90 25 0:50 / /run/severino-hq-secrets rw shared:1 master:2 propagate_from:3 - tmpfs tmpfs rw,noswap\n",
		"a sibling with a longer name":      diskRoot + ownMount + "91 25 0:51 / /run/severino-hq-secrets-other rw - ext4 /dev/sdb rw\n",
	}
	unprotected = map[string]string{
		"disk":                             diskRoot,
		"a disk mounted at the path":       diskRoot + swappable + on + "ext4 /dev/sdb rw\n",
		"swappable tmpfs":                  diskRoot + swappable + on + "tmpfs tmpfs rw,size=16384k\n",
		"under a swappable tmpfs":          diskRoot + swappable,
		"a lookalike option":               diskRoot + on + "tmpfs tmpfs rw,noswapfile\n",
		"a disk stacked on the tmpfs":      diskRoot + swappable + ownMount + "95 25 8:2 / /run/severino-hq-secrets rw - ext4 /dev/sdb rw\n",
		"a swappable tmpfs stacked on top": diskRoot + swappable + ownMount + "95 25 0:60 / /run/severino-hq-secrets rw - tmpfs tmpfs rw\n",
		"a tmpfs stacked on a disk":        diskRoot + on + "ext4 /dev/sdb rw\n" + ownMount,
		"an empty table":                   "",
		"an unreadable table":              "not a mount table\n",
		"noswap in the source name":        diskRoot + on + "tmpfs noswap rw\n",
	}
)

func TestOnlyMemoryThatIsNeverSwappedIsProtected(t *testing.T) {
	for _, dir := range []string{secretMount, secretMount + "/web"} {
		for name, table := range protected {
			if err := CheckMountInfo([]byte(table), dir); err != nil {
				t.Errorf("%s was refused for %s: %v", name, dir, err)
			}
		}
		for name, table := range unprotected {
			if err := CheckMountInfo([]byte(table), dir); !errors.Is(err, ErrHost) {
				t.Errorf("%s was accepted for %s", name, dir)
			}
		}
	}
}

// escapeMountPoint writes a path as mountinfo does, in octal for any byte
// that could split or mark a field.
func escapeMountPoint(path string) string {
	var out strings.Builder
	for _, b := range []byte(path) {
		if b <= ' ' || b >= 0x7f || b == '\\' || b == '-' {
			fmt.Fprintf(&out, `\%03o`, b)
			continue
		}
		out.WriteByte(b)
	}
	return out.String()
}

// Whatever the mount table says, a refusal is the host error, a yes needs a
// noswap tmpfs to have been said, and the mount stacked last at the
// directory decides: a disk or a swappable tmpfs on top is always refused.
func FuzzCheckMountInfo(f *testing.F) {
	for _, tables := range []map[string]string{protected, unprotected} {
		for _, table := range tables {
			f.Add([]byte(table), secretMount)
			f.Add([]byte(table), secretMount+"/web")
		}
	}
	f.Fuzz(func(t *testing.T, mountinfo []byte, dir string) {
		err := CheckMountInfo(mountinfo, dir)
		if err != nil && !errors.Is(err, ErrHost) {
			t.Fatalf("an untyped refusal: %v", err)
		}
		if err == nil && (!bytes.Contains(mountinfo, []byte("noswap")) || !bytes.Contains(mountinfo, []byte("tmpfs"))) {
			t.Fatal("accepted a table that mounts no noswap tmpfs")
		}
		if dir == "" {
			return
		}
		point := escapeMountPoint(dir)
		for _, top := range []string{"ext4 /dev/sdb rw", "tmpfs tmpfs rw,size=16384k"} {
			stacked := append(append(bytes.Clone(mountinfo), '\n'), "95 25 0:60 / "+point+" rw - "+top+"\n"...)
			if err := CheckMountInfo(stacked, dir); !errors.Is(err, ErrHost) {
				t.Fatalf("accepted %q with %s stacked on top", dir, top)
			}
		}
	})
}
