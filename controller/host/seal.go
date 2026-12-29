package host

import (
	"bytes"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/sealing"
)

// prepareSeal makes sure the controller has a sealing key and the web its
// public half: on every pass that is not a glance, and in a release before
// the web restarts, so no start of HQ comes before its key. Install's
// preflight is a pass, and comes before it enables the web. Its security
// properties:
//   - A seed is written once, when the directory holds none, and never
//     overwritten or removed: every value sealed to it depends on it. A
//     restore trades it with the database those values are in (Restore).
//   - The directory and seed are the controller's account's, and only a
//     pass's container mounts them, read-only, so the web, which runs as the
//     same account, never reaches them, and a pass cannot replace its key.
//   - The public key is derived from the seed and written by root, on
//     every pass where it differs, so it is always the seed's.
//
// Run as often as a pass is, it changes nothing once both are in place.
func (m *Machine) prepareSeal() error {
	key, held, err := heldSeed(m.Seal)
	if err == nil && !held {
		key, err = m.newSeed()
	}
	if err != nil {
		return err
	}
	if err := m.ownTree(m.Seal); err != nil {
		return err
	}
	return m.publishSealKey(key)
}

// heldSeed is the one sealing key in dir, or held false where it has none.
func heldSeed(dir string) (key sealing.Key, held bool, err error) {
	// A directory that cannot be read is an error, never one with no key.
	entries, err := os.ReadDir(dir)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return key, false, err
	}
	var seeds []string
	for _, entry := range entries {
		if filepath.Ext(entry.Name()) == ".seed" {
			seeds = append(seeds, filepath.Join(dir, entry.Name()))
		}
	}
	if len(seeds) == 0 {
		return key, false, nil
	}
	if len(seeds) > 1 {
		return key, false, fmt.Errorf("%s holds %d sealing keys, and which one the web seals to is not recorded", dir, len(seeds))
	}
	data, err := os.ReadFile(seeds[0])
	if err != nil {
		return key, false, err
	}
	if key, err = sealing.NewKey(data); err != nil {
		return key, false, fmt.Errorf("the sealing key %s: %w", seeds[0], err)
	}
	return key, true, nil
}

// newSeed writes a new seed beside where it belongs and links it into place,
// which fails rather than replaces when a seed is already there.
func (m *Machine) newSeed() (sealing.Key, error) {
	seed := make([]byte, sealing.SeedSize)
	if _, err := rand.Read(seed); err != nil {
		return sealing.Key{}, err
	}
	key, err := sealing.NewKey(seed)
	if err != nil {
		return sealing.Key{}, err
	}
	if err := atomicfile.WriteNew(filepath.Join(m.Seal, key.ID+".seed"), seed, 0o400); err != nil {
		return sealing.Key{}, fmt.Errorf("the sealing key could not be written: %w", err)
	}
	fmt.Fprintln(m.Out, "A sealing key was made for the controller.")
	return key, nil
}

// sealPublicBytes is the size of the file publishSealKey writes.
var sealPublicBytes = base64.StdEncoding.EncodedLen(sealing.PublicKeySize) + len("\n")

// publishSealKey writes key's public half where the web unit binds it from,
// unless it is there already.
func (m *Machine) publishSealKey(key sealing.Key) error {
	want := []byte(base64.StdEncoding.EncodeToString(key.PublicKey()) + "\n")
	if have, err := os.ReadFile(m.SealPublic); err == nil && bytes.Equal(have, want) {
		return nil
	} else if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return atomicfile.WriteFile(m.SealPublic, want, 0o644)
}
