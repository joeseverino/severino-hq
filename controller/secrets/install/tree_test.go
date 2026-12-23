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
	"syscall"
	"testing"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
)

func tmpfs(string) error { return nil }

// layout is a host's directories under a temporary root, owned by this account.
func layout(t *testing.T) Layout {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	found := Layout{SecretDir: filepath.Join(root, "secrets"), RuntimeDir: filepath.Join(root, "runtime"),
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

func inode(t *testing.T, path string) uint64 {
	t.Helper()
	info, err := os.Lstat(path)
	if err != nil {
		t.Fatal(err)
	}
	return uint64(info.Sys().(*syscall.Stat_t).Ino)
}

func read(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestRuntimePathRefusals(t *testing.T) {
	for _, dir := range []string{
		"/run/severino-hq", "/run/severino-hq/credentials", "/run//severino-hq", "/run/./severino-hq",
		"/run/../run/secrets", "/run/severino-hq-secrets/", "/run/severino-hq-secrets/.", "/run/severino-hq-secrets/..",
		"run/severino-hq-secrets", "", "./secrets",
	} {
		if err := ValidateRuntimePath(dir); !errors.Is(err, ErrHost) {
			t.Errorf("%q was accepted", dir)
		}
	}
	if err := ValidateRuntimePath("/run/severino-hq-secrets"); err != nil {
		t.Fatal(err)
	}
}

// Each directory is the renderer's own, private, real and in memory, or
// nothing is made in it, and nothing a link stands for is changed.
func TestAnUnsafeDirectoryIsRefusedAsItIsFound(t *testing.T) {
	disk := hostError("Controller secret directory must be on tmpfs.")
	linked := func(place func(*Layout) *string) func(*testing.T, *Layout, string) {
		return func(t *testing.T, l *Layout, elsewhere string) {
			os.Remove(*place(l))
			must(t, os.Symlink(elsewhere, *place(l)))
		}
	}
	runtime := func(l *Layout) *string { return &l.RuntimeDir }
	web := func(l *Layout) *string { return &l.WebDir }
	secrets := func(l *Layout) *string { return &l.SecretDir }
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
		"the doorbell directory":            {change: func(_ *testing.T, l *Layout, _ string) { l.RuntimeDir = "/run/severino-hq" }},
		"a web directory that is a link":    {change: linked(web), asked: []func(*Layout) *string{runtime}},
		"a secret directory that is a link": {change: linked(secrets)},
		"a relative secret directory":       {change: func(_ *testing.T, l *Layout, _ string) { l.SecretDir = "secrets" }},
		"a runtime directory on a disk":     {disk: runtime, asked: []func(*Layout) *string{runtime}},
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

// The environment file is bind-mounted into a running container, which keeps
// the inode it was given, so the renderer's own file is rewritten in place.
func TestInPlaceInstall(t *testing.T) {
	tree := open(t)
	uid, gid := os.Getuid(), os.Getgid()
	path := filepath.Join(tree.Layout.WebDir, AppEnvName)
	var before uint64
	for _, step := range []struct {
		why, data string
		changed   bool
	}{
		{"a fresh destination", "SECRET='one'\n", true}, {"new content", "SECRET='two'\n", true},
		{"the same content", "SECRET='two'\n", false}, {"shorter content", "S=1\n", true},
	} {
		changed, err := InPlace(tree.Web(), AppEnvName, []byte(step.data), uid, gid, 0o400)
		if err != nil || changed != step.changed || read(t, path) != step.data {
			t.Fatalf("%s: changed=%t %v", step.why, changed, err)
		}
		if info, _ := os.Stat(path); info.Mode().Perm() != 0o400 || before != 0 && inode(t, path) != before {
			t.Fatalf("%s: mode %o, or the file lost its inode", step.why, info.Mode().Perm())
		}
		before = inode(t, path)
	}
	if entries, _ := os.ReadDir(tree.Layout.WebDir); len(entries) != 1 {
		t.Fatalf("temporary files were left: %d entries", len(entries))
	}
}

// What stands at a name and is not one plain file of the renderer's own, with
// the mode it gave it, is never read as its own and never written through.
func TestOnlyAFileOfItsOwnIsReadOrWritten(t *testing.T) {
	tree := open(t)
	dir, uid, gid := tree.Layout.WebDir, os.Getuid(), os.Getgid()
	at := func(name string) string { return filepath.Join(dir, name) }
	system := filepath.Join(filepath.Dir(tree.Layout.RuntimeDir), "system-file")
	file(t, system, "system", 0o400)
	file(t, at("own"), "theirs", 0o400)
	must(t, os.Symlink(system, at("linked")), os.Symlink(at("nowhere"), at("dangling")),
		os.Link(system, at("hardlinked")), os.Mkdir(at("dir"), 0o700))
	if data, ok := Read(tree.Web(), "own", uid, 0o400); !ok || string(data) != "theirs" {
		t.Fatal("an own file is not trusted")
	}
	if _, ok := Read(tree.Web(), "own", uid, 0o600); ok {
		t.Error("a file with another mode is trusted")
	}
	if _, ok := Read(tree.Web(), "absent", uid, 0o400); ok {
		t.Error("a missing file is trusted")
	}
	for name, owner := range map[string]int{"linked": uid, "dangling": uid, "hardlinked": uid, "dir": uid, "own": uid + 1,
		"../escaped": uid, "/etc/escaped": uid, "sub/../../escaped": uid} {
		if _, ok := Read(tree.Web(), name, owner, 0o400); ok {
			t.Errorf("%s is trusted", name)
		}
		changed, err := InPlace(tree.Web(), name, []byte("SECRET='three'\n"), owner, gid, 0o400)
		if err == nil || changed || !strings.Contains(name, "/") && !errors.Is(err, ErrHost) {
			t.Errorf("%s was written: %v", name, err)
		}
	}
	if read(t, system) != "system" || read(t, at("own")) != "theirs" {
		t.Error("another file was overwritten")
	}
	for _, path := range []string{at("nowhere"), filepath.Join(tree.Layout.RuntimeDir, "escaped")} {
		if _, err := os.Lstat(path); err == nil {
			t.Errorf("%s was made", path)
		}
	}
}

func TestLockRefusesASecondRenderer(t *testing.T) {
	first := open(t)
	found := first.Layout
	second, err := Open(found, tmpfs)
	must(t, err)
	defer second.Close()
	unlock, err := first.Lock()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := second.Lock(); !errors.Is(err, ErrBusy) {
		t.Fatalf("a second renderer took the lock: %v", err)
	}
	unlock()
	again, err := second.Lock()
	if err != nil {
		t.Fatalf("the lock outlived its holder: %v", err)
	}
	again()
	// The lock is a file of its own; a link at its name is not followed.
	os.Remove(filepath.Join(found.RuntimeDir, lockName))
	must(t, os.Symlink(filepath.Join(found.RuntimeDir, "elsewhere"), filepath.Join(found.RuntimeDir, lockName)))
	if _, err := first.Lock(); !errors.Is(err, ErrHost) {
		t.Fatalf("a linked lock file was followed: %v", err)
	}
}

func TestSSHLockWaitsForAReaderAndGivesUpWithTheContext(t *testing.T) {
	tree := open(t)
	// The launcher's shared lock, as flock(1) takes it.
	reader, err := os.OpenFile(filepath.Join(tree.Layout.RuntimeDir, sshLockName), os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	if err := syscall.Flock(int(reader.Fd()), syscall.LOCK_SH); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := tree.LockSSH(ctx, clock.Sleep); !errors.Is(err, ErrHost) {
		t.Fatalf("the exclusive lock was taken over a reader: %v", err)
	}
	if err := syscall.Flock(int(reader.Fd()), syscall.LOCK_UN); err != nil {
		t.Fatal(err)
	}
	unlock, err := tree.LockSSH(context.Background(), clock.Sleep)
	if err != nil {
		t.Fatal(err)
	}
	if syscall.Flock(int(reader.Fd()), syscall.LOCK_SH|syscall.LOCK_NB) == nil {
		t.Fatal("a reader got in while the renderer held the lock")
	}
	unlock()
}

func TestStagingIsPrivateAndOnlyItsOwnIsRemoved(t *testing.T) {
	tree := open(t)
	runtime, uid, gid := tree.Layout.RuntimeDir, os.Getuid(), os.Getgid()
	abandoned, launcher := filepath.Join(runtime, ".refresh.abandoned"), filepath.Join(runtime, "run.launcher")
	// A directory a killed run left, and a launcher's run directory beside it.
	must(t, os.MkdirAll(filepath.Join(abandoned, "ssh"), 0o700), os.Mkdir(launcher, 0o700))
	file(t, filepath.Join(abandoned, "ssh", "edge"), "old key", 0o400)
	// The run's own lock is not staging: taking a stage leaves it held.
	unlock, err := tree.Lock()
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
	if _, err := second.Lock(); !errors.Is(err, ErrBusy) {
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

// A document no container is mounted on is replaced by a rename, so a reader
// has a whole old or new one, and whatever else stood at the name is gone.
func TestRenameInstallReplacesTheInodeOnlyWhenTheFileDiffers(t *testing.T) {
	tree := open(t)
	path, elsewhere := filepath.Join(tree.Layout.RuntimeDir, ConnectionsName), filepath.Join(tree.Layout.RuntimeDir, "elsewhere")
	for _, step := range []struct {
		why, data string
		stood     func() error
		same      func([]byte) bool
		kept      string
	}{
		{why: "a first install", data: "one"},
		{why: "the same content", data: "one", kept: "one"},
		{why: "new content", data: "two"},
		{why: "content its comparison calls the same", data: "three", same: func([]byte) bool { return true }, kept: "two"},
		{why: "a wrong mode", data: "two", stood: func() error { return os.Chmod(path, 0o644) }},
		{why: "a link at the name", data: "four", stood: func() error { return errors.Join(os.Remove(path), os.Symlink(elsewhere, path)) }},
		{why: "a directory at the name", data: "five", stood: func() error {
			return errors.Join(os.Remove(path), os.MkdirAll(filepath.Join(path, "nested"), 0o700))
		}},
	} {
		if step.stood != nil {
			must(t, step.stood())
		}
		var before uint64
		if _, err := os.Lstat(path); err == nil {
			before = inode(t, path)
		}
		stage, err := tree.NewStage()
		must(t, err, stage.Write("connections", []byte(step.data), os.Getuid(), os.Getgid(), 0o400))
		changed, err := stage.Rename("connections", ConnectionsName, []byte(step.data), 0o400, step.same)
		stage.Close()
		want := step.data
		if step.kept != "" {
			want = step.kept
		}
		if err != nil || changed != (step.kept == "") || changed == (inode(t, path) == before) || read(t, path) != want {
			t.Fatalf("%s: changed=%t, holds %q: %v", step.why, changed, read(t, path), err)
		}
	}
	if _, err := os.Lstat(elsewhere); err == nil {
		t.Fatal("the link was written through")
	}
}

func TestPruneDropsEverythingNotWanted(t *testing.T) {
	tree := open(t)
	must(t, tree.EnsureSSHDir())
	dir, wanted := filepath.Join(tree.Layout.RuntimeDir, SSHDirName), map[string]bool{"edge": true, "edge.pub": true}
	for _, name := range []string{"edge", "edge.pub", "retired", ".hidden"} {
		file(t, filepath.Join(dir, name), "x", 0o400)
	}
	must(t, os.MkdirAll(filepath.Join(dir, "stray", "deep"), 0o700))
	for _, want := range []bool{true, false} {
		changed, err := tree.PruneSSH(wanted)
		if entries, _ := os.ReadDir(dir); err != nil || changed != want || len(entries) != 2 {
			t.Fatalf("pruning left %d entries, changed=%t: %v", len(entries), changed, err)
		}
	}
	// A link in place of the directory is refused, not followed.
	must(t, os.RemoveAll(dir), os.Symlink(tree.Layout.SecretDir, dir))
	if err := tree.EnsureSSHDir(); !errors.Is(err, ErrHost) {
		t.Fatalf("a linked identity directory was accepted: %v", err)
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
