package host

import (
	"cmp"
	"crypto/rand"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// envVariable is one variable of an application environment, as the renderer
// writes it (project.Quoted).
var envVariable = regexp.MustCompile(`(?m)^([A-Z][A-Z0-9_]+)='((?:[^']|'\\'')*)'$`)

// prepareSecretKey makes sure this host holds HQ's signing key: every setup
// does, before it starts or restarts HQ. Its security properties:
//   - The key is made here, of 256 random bits, once, and only a restore
//     replaces it. It is in no environment, argument or log line, and in an
//     archive only inside its encryption (Backup).
//   - The file is the web's account's alone, in a directory only root
//     enters, and only a web's container mounts it, read-only. The
//     controller, which runs as the same account, is never lent it.
//
// Where the application environment holds a key, that key is the one kept, so
// a host whose vault gave HQ its key signs with the same one and ends no
// session. This goes once no host's item holds one.
func (m *Machine) prepareSecretKey() error {
	dir, name := filepath.Split(m.SecretKey)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	if _, err := os.Lstat(m.SecretKey); errors.Is(err, fs.ErrNotExist) {
		key := rand.Text() + rand.Text()
		held, err := renderedEnv(m.AppEnv)
		if err != nil {
			return err
		}
		key = cmp.Or(held["DJANGO_SECRET_KEY"], key)
		if err := atomicfile.WriteNew(m.SecretKey, []byte(key), 0o400); err != nil {
			return fmt.Errorf("HQ's signing key could not be written: %w", err)
		}
		fmt.Fprintln(m.Out, "HQ's signing key was made.")
	} else if err != nil {
		return err
	}
	// Every time, so a run cut off before it is made good.
	root, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer root.Close()
	return m.Owner(root, name)
}

// renderedEnv is each variable of the application environment at path, which
// is what the host's 1Password item gives HQ: none where none was rendered.
func renderedEnv(path string) (map[string]string, error) {
	env, err := os.ReadFile(path)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	held := map[string]string{}
	for _, variable := range envVariable.FindAllSubmatch(env, -1) {
		held[string(variable[1])] = strings.ReplaceAll(string(variable[2]), `'\''`, "'")
	}
	return held, nil
}
