package host

import (
	"context"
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

// itemKey is the signing key in an application environment, one line of the
// renderer's KEY='value'.
var itemKey = regexp.MustCompile(`(?m)^DJANGO_SECRET_KEY='((?:[^']|'\\'')+)'$`)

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
func (m *Machine) prepareSecretKey(ctx context.Context) error {
	dir, name := filepath.Split(m.SecretKey)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	if _, err := os.Lstat(m.SecretKey); errors.Is(err, fs.ErrNotExist) {
		key := rand.Text() + rand.Text()
		if held, err := m.vaultKey(); err != nil {
			return err
		} else if held != "" {
			key = held
		}
		// First, so a key made here is never without it (Checker.copied).
		here, err := machineID(ctx, m.Command)
		if err != nil {
			return err
		}
		if err := atomicfile.WriteFile(filepath.Join(m.State, keysMachineName), []byte(here+"\n"), 0o644); err != nil {
			return err
		}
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

// vaultKey is the signing key the application environment holds, "" where the
// host's vault gave HQ none.
func (m *Machine) vaultKey() (string, error) {
	env, err := os.ReadFile(m.AppEnv)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return "", err
	}
	if held := itemKey.FindSubmatch(env); held != nil {
		return strings.ReplaceAll(string(held[1]), `'\''`, "'"), nil
	}
	return "", nil
}
