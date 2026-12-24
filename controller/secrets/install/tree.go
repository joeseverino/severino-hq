// Package install owns every file the renderer touches: the private
// directories, the locks, the staging directory, and the two ways a rendered
// file reaches its place. Every path is opened beneath an os.Root, so no
// write can leave the directory it was meant for.
package install

import (
	"bytes"
	"context"
	"crypto/rand"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/ownfile"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/bounded"
)

// Names inside the layout. The application environment keeps the name and
// format hq/config/settings.py loads.
const (
	AppEnvName      = hostcore.AppEnvName
	ConnectionsName = "controller-connections.json"
	SSHDirName      = "ssh"
	lockName        = "refresh.lock"
	stagePrefix     = ".refresh."
	maxFileBytes    = 16 << 20
)

// ErrHost is a host that is not as the renderer requires; ErrBusy another
// renderer holding the lock. Match with errors.Is.
var (
	ErrHost = errors.New("the host was refused")
	ErrBusy = errors.New("secret refresh is already running")
)

type refusal struct{ message string }

func (e *refusal) Error() string { return e.message }
func (e *refusal) Unwrap() error { return ErrHost }

// Refuse is a refusal of the host in these words, which are logged.
func Refuse(parts ...string) error { return &refusal{message: strings.Join(parts, "")} }

// Layout is where everything lives and who owns it.
type Layout struct {
	// SecretDir is the renderer's directory on disk, under the deploy checkout.
	SecretDir string
	// RuntimeDir is the private tmpfs: connections, identities, staging.
	RuntimeDir string
	// WebDir holds the application environment the web container binds.
	WebDir string
	// RootUID and RootGID own the directories and the controller's files;
	// WebUID and WebGID own the application environment.
	RootUID, RootGID, WebUID, WebGID int
}

var owner = hostcore.Ownership

// openPrivate opens a directory that must already be a real directory, not a
// link, owned by uid with mode 0700, and returns it as a root.
func openPrivate(dir string, uid int, what string) (*os.Root, error) {
	listed, err := os.Lstat(dir)
	if err != nil || listed.Mode()&os.ModeSymlink != 0 || !listed.IsDir() {
		return nil, Refuse(what, " must be a directory, not a link.")
	}
	// A link above the directory would let the mount check answer for
	// somewhere else.
	if resolved, err := filepath.EvalSymlinks(dir); err != nil || resolved != dir {
		return nil, Refuse(what, " must not be reached through a link.")
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, Refuse(what, " could not be opened.")
	}
	opened, err := root.Stat(".")
	held, _, ok := owner(listed)
	if err != nil || !os.SameFile(listed, opened) || !ok || held != uid || opened.Mode().Perm() != 0o700 {
		root.Close()
		return nil, Refuse(what, " must be owned by uid ", strconv.Itoa(uid), " with mode 0700.")
	}
	return root, nil
}

// ensurePrivate makes dir a directory only uid can enter, as `install -d -m
// 700` did, but never through a link.
func ensurePrivate(dir string, uid, gid int, what string) error {
	if _, err := os.Lstat(dir); errors.Is(err, fs.ErrNotExist) {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return Refuse(what, " could not be created.")
		}
	}
	handle, err := os.OpenFile(dir, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_DIRECTORY, 0)
	if err != nil {
		return Refuse(what, " must be a directory, not a link.")
	}
	defer handle.Close()
	if err := handle.Chown(uid, gid); err != nil {
		return Refuse(what, " could not be given to uid ", strconv.Itoa(uid), ".")
	}
	if err := handle.Chmod(0o700); err != nil {
		return Refuse(what, " could not be closed to other accounts.")
	}
	return nil
}

// Tree is the opened layout.
type Tree struct {
	Layout  Layout
	runtime *os.Root
	web     *os.Root
}

// Open checks the layout and opens it. Nothing is read from 1Password before
// this has passed: a disk-backed or swappable runtime directory is refused
// first.
func Open(layout Layout, mounts MountChecker) (*Tree, error) {
	if err := ensurePrivate(layout.SecretDir, layout.RootUID, layout.RootGID, "The secret directory"); err != nil {
		return nil, err
	}
	tree := &Tree{Layout: layout}
	var err error
	if tree.runtime, err = openPrivate(layout.RuntimeDir, layout.RootUID, "Controller secret directory"); err != nil {
		return nil, err
	}
	if err := mounts(layout.RuntimeDir); err != nil {
		tree.Close()
		return nil, err
	}
	if err := ensurePrivate(layout.WebDir, layout.RootUID, layout.RootGID, "The web secret directory"); err != nil {
		tree.Close()
		return nil, err
	}
	if tree.web, err = openPrivate(layout.WebDir, layout.RootUID, "The web secret directory"); err != nil {
		tree.Close()
		return nil, err
	}
	// The application environment is as secret as the rest: its directory is
	// held to the same memory.
	if err := mounts(layout.WebDir); err != nil {
		tree.Close()
		return nil, err
	}
	return tree, nil
}

// Close releases the directory handles.
func (t *Tree) Close() {
	for _, root := range []*os.Root{t.runtime, t.web} {
		if root != nil {
			root.Close()
		}
	}
}

// Lock refuses a concurrent run. The lock is not about speed: two renderers
// interleaving their installs is how a host ends up holding files from two
// different reads of the vault. It lives on the runtime tmpfs, which only root
// can enter and whose parent only root can change; a lock under the checkout
// could be held, or swapped, by the account that deploys.
func (t *Tree) Lock(ctx context.Context) (func(), error) {
	unlock, err := t.lock(lockName, 0).Exclusive(ctx)
	if errors.As(err, new(flock.Held)) {
		return nil, ErrBusy
	}
	return unlock, asHost(err)
}

// LockSSH serializes the connections document and the identities as one
// generation: the launcher holds the shared lock while it copies them.
func (t *Tree) LockSSH(ctx context.Context) (func(), error) {
	unlock, err := t.lock(hostcore.IdentityLockName, hostcore.IdentityLockWait).Exclusive(ctx)
	return unlock, asHost(err)
}

func (t *Tree) lock(name string, wait time.Duration) flock.Lock {
	return flock.Lock{Path: filepath.Join(t.Layout.RuntimeDir, name), Wait: wait, Within: t.runtime}
}

func asHost(err error) error {
	if err == nil {
		return nil
	}
	return Refuse(err.Error())
}

// Stage is one run's staging directory on the private tmpfs. Everything is
// read, validated and written here before any installed file is touched.
type Stage struct {
	tree *Tree
	name string
	root *os.Root
}

// NewStage clears what a killed run left and makes this run's directory. Call
// it holding the lock: under it, any other staging directory is abandoned.
func (t *Tree) NewStage() (*Stage, error) {
	directory, err := t.runtime.Open(".")
	if err != nil {
		return nil, Refuse("The controller secret directory could not be read.")
	}
	names, err := directory.Readdirnames(-1)
	directory.Close()
	if err != nil {
		return nil, Refuse("The controller secret directory could not be read.")
	}
	for _, name := range names {
		if strings.HasPrefix(name, stagePrefix) {
			if err := t.runtime.RemoveAll(name); err != nil {
				return nil, Refuse("An abandoned staging directory could not be removed.")
			}
		}
	}
	name := stagePrefix + rand.Text()
	if err := t.runtime.Mkdir(name, 0o700); err != nil {
		return nil, Refuse("The staging directory could not be created.")
	}
	root, err := t.runtime.OpenRoot(name)
	if err != nil {
		t.runtime.RemoveAll(name)
		return nil, Refuse("The staging directory could not be opened.")
	}
	return &Stage{tree: t, name: name, root: root}, nil
}

// Close removes only this run's staging directory.
func (s *Stage) Close() {
	s.root.Close()
	s.tree.runtime.RemoveAll(s.name)
}

// Mkdir makes a private directory in the stage.
func (s *Stage) Mkdir(name string) error {
	if err := s.root.Mkdir(name, 0o700); err != nil {
		return Refuse("A staging directory could not be created.")
	}
	return nil
}

// Write stages one file with its final owner and mode.
func (s *Stage) Write(name string, data []byte, uid, gid int, mode fs.FileMode) error {
	file, err := s.root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return Refuse("A file could not be staged.")
	}
	_, err = file.Write(data)
	if err == nil {
		err = file.Chown(uid, gid)
	}
	if err == nil {
		err = file.Chmod(mode)
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return Refuse("A file could not be staged.")
	}
	return nil
}

// Read returns an installed file's bytes if it is still the file the renderer
// installed: uid's own, and with this mode.
func Read(root *os.Root, name string, uid int, mode fs.FileMode) ([]byte, bool) {
	file, info, err := ownfile.Open(root, name, uid, 0)
	if err != nil {
		return nil, false
	}
	defer file.Close()
	if info.Mode().Perm() != mode {
		return nil, false
	}
	data, err := bounded.Read(file, maxFileBytes, errLonger)
	return data, err == nil
}

// errLonger is a file that holds more than is asked of it.
var errLonger = errors.New("longer")

// InPlace installs data at name beneath root, keeping the inode when the file
// exists: replacing it would break a single-file bind mount, and the running
// container would keep the old file indefinitely. The cost is that this is not
// an atomic swap. Anything at the name that is not a file of uid's own (a link
// to a system file, a hard link, a directory) is refused rather than written
// through, followed or re-owned.
func InPlace(root *os.Root, name string, data []byte, uid, gid int, mode fs.FileMode) (bool, error) {
	current, info, err := ownfile.Open(root, name, uid, 0)
	if errors.Is(err, fs.ErrNotExist) {
		// A fresh destination: written beside it, then renamed into place.
		file, err := atomicfile.CreateIn(root, name, mode)
		if err == nil {
			defer file.Discard()
			_, err = file.Write(data)
		}
		if err == nil {
			err = file.Chown(uid, gid)
		}
		if err == nil {
			err = file.Replace()
		}
		if err != nil {
			return false, Refuse("Could not create ", name, ".")
		}
		return true, nil
	}
	if err != nil {
		return false, Refuse("Refusing to write ", name, ": it is not a file only uid ", strconv.Itoa(uid), " owns.")
	}
	defer current.Close()
	existing, err := bounded.Read(current, len(data), errLonger)
	if err != nil && !errors.Is(err, errLonger) {
		return false, Refuse("Could not read ", name, ".")
	}
	if err == nil && bytes.Equal(existing, data) {
		if current.Chown(uid, gid) != nil || current.Chmod(mode) != nil {
			return false, Refuse("Could not set the owner and mode of ", name, ".")
		}
		return false, nil
	}
	// Writable by its owner for the write; an unprivileged run needs it, root does not.
	if info.Mode().Perm()&0o200 == 0 {
		if err := current.Chmod(0o600); err != nil {
			return false, Refuse("Could not open ", name, " for writing.")
		}
	}
	writer, err := root.OpenFile(name, os.O_WRONLY, 0)
	if err != nil {
		return false, Refuse("Could not open ", name, " for writing.")
	}
	defer writer.Close()
	// The same inode that was checked, not whatever is at the name now.
	if opened, err := writer.Stat(); err != nil || !os.SameFile(info, opened) {
		return false, Refuse("Refusing to write ", name, ": it changed while it was being checked.")
	}
	if err = writer.Truncate(0); err == nil {
		_, err = writer.Write(data)
	}
	if err == nil {
		err = writer.Chown(uid, gid)
	}
	if err == nil {
		err = writer.Chmod(mode)
	}
	if err == nil {
		err = writer.Sync()
	}
	if err != nil {
		return false, Refuse("Could not write ", name, ".")
	}
	return true, nil
}

// Runtime is the opened runtime directory.
func (t *Tree) Runtime() *os.Root { return t.runtime }

// Web is the opened web directory.
func (t *Tree) Web() *os.Root { return t.web }

// Rename moves a staged file over name in the runtime directory when the
// installed one differs: on one tmpfs, so each reader sees a complete old or
// new file. same compares an installed file to the staged one; nil compares bytes.
func (s *Stage) Rename(staged, name string, staging []byte, mode fs.FileMode, same func([]byte) bool) (bool, error) {
	runtime := s.tree.runtime
	if installed, ok := Read(runtime, name, s.tree.Layout.RootUID, mode); ok {
		if (same != nil && same(installed)) || (same == nil && bytes.Equal(installed, staging)) {
			return false, nil
		}
	}
	// A directory at the name cannot be renamed over; nothing else belongs there.
	if listed, err := runtime.Lstat(name); err == nil && listed.IsDir() {
		if err := runtime.RemoveAll(name); err != nil {
			return false, Refuse("Could not replace ", name, ".")
		}
	}
	if err := runtime.Rename(s.name+"/"+staged, name); err != nil {
		return false, Refuse("Could not install ", name, ".")
	}
	return true, nil
}

// PruneSSH drops every entry of the identity directory that is not wanted:
// a connection that no longer exists takes its identity with it.
func (t *Tree) PruneSSH(wanted map[string]bool) (bool, error) {
	directory, err := t.runtime.Open(SSHDirName)
	if err != nil {
		return false, Refuse("The identity directory could not be read.")
	}
	names, err := directory.Readdirnames(-1)
	directory.Close()
	if err != nil {
		return false, Refuse("The identity directory could not be read.")
	}
	changed := false
	for _, name := range names {
		if wanted[name] {
			continue
		}
		if err := t.runtime.RemoveAll(SSHDirName + "/" + name); err != nil {
			return changed, Refuse("A retired identity could not be removed.")
		}
		changed = true
	}
	return changed, nil
}

// EnsureSSHDir makes the identity directory, refusing a link in its place.
func (t *Tree) EnsureSSHDir() error {
	if err := t.runtime.Mkdir(SSHDirName, 0o700); err != nil && !errors.Is(err, fs.ErrExist) {
		return Refuse("The identity directory could not be created.")
	}
	listed, err := t.runtime.Lstat(SSHDirName)
	if err != nil || !listed.IsDir() {
		return Refuse("The identity directory must be a directory, not a link.")
	}
	return nil
}

// WriteAtomic replaces name in the runtime directory with data in one rename.
func (t *Tree) WriteAtomic(name string, data []byte, mode fs.FileMode) error {
	if err := atomicfile.WriteFileIn(t.runtime, name, data, mode); err != nil {
		return Refuse("Could not write ", name, ".")
	}
	return nil
}
