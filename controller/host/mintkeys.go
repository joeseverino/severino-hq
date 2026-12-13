package host

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// keyName is a Worker secret's name, which is the key file's.
var keyName = regexp.MustCompile(`^[A-Z][A-Z0-9_]*$`)

// MintKeys makes in dir each secret the file at list names, one a line,
// that is not there yet: 32 random bytes in hex, with no newline, since the
// Worker embeds the file whole.
// A key already made is kept, so a sender holding it keeps working across
// restarts and releases.
//
// Its security properties: dir is root's alone (the tmpfiles rule), so no
// account on the host reads a key; each file is readable by any account
// within a container it is bind-mounted into, whichever user that
// container's sender runs as, since dockerd mounts it as root. A key is
// written whole (atomicfile), so a reader never sees half of one.
func MintKeys(dir, list string) error {
	named, err := os.ReadFile(list)
	if err != nil {
		return err
	}
	for name := range strings.FieldsSeq(string(named)) {
		if !keyName.MatchString(name) {
			return fmt.Errorf("%q is not a Worker secret's name", name)
		}
		path := filepath.Join(dir, name)
		if held, err := os.Stat(path); err == nil && held.Size() > 0 {
			continue
		} else if err != nil && !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		key := make([]byte, 32)
		if _, err := rand.Read(key); err != nil {
			return err
		}
		if err := atomicfile.WriteFile(path, []byte(hex.EncodeToString(key)), 0o644); err != nil {
			return err
		}
	}
	return nil
}
