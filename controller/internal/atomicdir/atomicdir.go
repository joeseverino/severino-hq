// Package atomicdir puts a directory in place of another whole. It stands
// apart from atomicfile so a root program that swaps none links none of the
// x/sys module it needs.
package atomicdir

import (
	"crypto/rand"
	"errors"
	"io/fs"
	"os"
	"syscall"
)

// Replace puts staged at dir, on one filesystem, and leaves what dir held at
// staged's name for the caller to remove. The two trade names in one step; a
// filesystem that cannot do that gets a rename each, between which a reader
// finds no dir, and dir holds what it held again when staged cannot follow.
func Replace(staged, dir string) error { return replace(exchange, staged, dir) }

func replace(exchange func(a, b string) error, staged, dir string) error {
	err := exchange(staged, dir)
	if errors.Is(err, errors.ErrUnsupported) || errors.Is(err, syscall.EINVAL) {
		old := staged + "." + rand.Text()
		if err = os.Rename(dir, old); err == nil {
			if err = os.Rename(staged, dir); err != nil {
				return errors.Join(err, os.Rename(old, dir))
			}
			return os.Rename(old, staged)
		}
	}
	if errors.Is(err, fs.ErrNotExist) {
		return os.Rename(staged, dir)
	}
	return err
}
