// Package ownfile opens and reads a file across a boundary: one plain file of
// the account expected to have written it, judged on the file that was opened.
package ownfile

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"

	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// Open opens name beneath root when it is a regular file with one name, not a
// link, owned by uid and with no permission in closed. A pipe or a device at
// the name is refused without waiting on it, and so is a file swapped in
// while it was judged: an os.Root follows a link that stays beneath it,
// whatever flag it is given, so what was opened is held to what was listed.
// Nothing at the name is fs.ErrNotExist.
func Open(root *os.Root, name string, uid int, closed fs.FileMode) (*os.File, fs.FileInfo, error) {
	listed, err := root.Lstat(name)
	if err != nil {
		return nil, nil, err
	}
	if !listed.Mode().IsRegular() {
		return nil, nil, errors.New("not a regular file")
	}
	file, err := root.OpenFile(name, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil, err
	}
	opened, err := file.Stat()
	if err == nil {
		owner, links, ok := hostcore.Ownership(opened)
		switch {
		case !os.SameFile(listed, opened):
			err = errors.New("replaced while it was opened")
		case !ok || owner != uid || links != 1:
			err = fmt.Errorf("not a single-link file owned by uid %d", uid)
		case opened.Mode().Perm()&closed != 0:
			err = errors.New("open to another account")
		}
	}
	if err != nil {
		file.Close()
		return nil, nil, err
	}
	return file, opened, nil
}

// Read is all of the file at path, as Open admits it, when that is at most
// limit bytes.
func Read(path string, uid int, closed fs.FileMode, limit int) ([]byte, error) {
	root, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	defer root.Close()
	file, _, err := Open(root, filepath.Base(path), uid, closed)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	return bounded.Read(file, limit, fmt.Errorf("over %d bytes", limit))
}
