// Package flock is the one way a root program takes a lock on the host: the
// renderer, the launchers and a deploy against each other, and against a less
// trusted account.
package flock

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Lock is a flock(2) lock on a file of its own.
//   - Its directory is one only this process's account can change, checked on
//     every take on the directory the file is then opened beneath, so no other
//     account can plant a symlink at the path, swap the file for one it holds,
//     or hold the lock to stall root.
//   - A symlink at the path is refused rather than followed to create
//     another file.
//   - A take waits at most Wait and stops with its context, and one that ran
//     out names the lock (Held).
type Lock struct {
	Path string
	// Wait is how long a take waits for a holder of the other kind; zero
	// tries once.
	Wait time.Duration
	// Within is the lock's directory where the caller holds it open already:
	// a take refuses any other directory found at the path.
	Within *os.Root
}

// Held is a take that found the lock still held when its wait ran out.
type Held struct{ Path string }

func (e Held) Error() string { return "timed out waiting for the lock " + e.Path }

// Shared holds the lock beside other shared holders, while no one holds it
// exclusively, until the returned release.
func (l Lock) Shared(ctx context.Context) (func(), error) { return l.take(ctx, syscall.LOCK_SH) }

// Exclusive holds the lock alone until the returned release.
func (l Lock) Exclusive(ctx context.Context) (func(), error) { return l.take(ctx, syscall.LOCK_EX) }

func (l Lock) take(ctx context.Context, how int) (func(), error) {
	file, err := l.open()
	if err != nil {
		return nil, fmt.Errorf("the lock %s could not be opened: %w", l.Path, err)
	}
	deadline := time.Now().Add(l.Wait)
	for {
		err := syscall.Flock(int(file.Fd()), how|syscall.LOCK_NB)
		switch {
		case err == nil:
			return func() { file.Close() }, nil
		case errors.Is(err, syscall.EINTR):
			continue
		case !errors.Is(err, syscall.EWOULDBLOCK):
			file.Close()
			return nil, fmt.Errorf("the lock %s could not be taken: %w", l.Path, err)
		case !time.Now().Before(deadline):
			file.Close()
			return nil, Held{l.Path}
		}
		if err := clock.Sleep(ctx, 200*time.Millisecond); err != nil {
			file.Close()
			return nil, fmt.Errorf("the wait for the lock %s was stopped: %w", l.Path, err)
		}
	}
}

func (l Lock) open() (*os.File, error) {
	dir := filepath.Dir(l.Path)
	listed, err := os.Lstat(dir)
	if err != nil {
		return nil, err
	}
	root := l.Within
	if root == nil {
		if root, err = os.OpenRoot(dir); err != nil {
			return nil, err
		}
		defer root.Close()
	}
	opened, err := root.Stat(".")
	if err != nil {
		return nil, err
	}
	// SameFile refuses a link in the directory's place too: listed is the link.
	if uid, _, ok := hostcore.Ownership(opened); !os.SameFile(listed, opened) || !ok || uid != os.Geteuid() || opened.Mode().Perm()&0o022 != 0 {
		return nil, errors.New("another account can change its directory")
	}
	// An os.Root follows a link that stays beneath it, whatever flag it is
	// given. Only this account can put one there between the look and the open.
	name := filepath.Base(l.Path)
	if found, err := root.Lstat(name); err == nil && !found.Mode().IsRegular() {
		return nil, errors.New("it is not a regular file")
	}
	return root.OpenFile(name, os.O_CREATE|os.O_RDONLY, 0o600)
}
