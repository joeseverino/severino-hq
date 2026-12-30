package host

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// FormerKeys are the files that held caller's key before its signer did: the
// web's beside its database on the data volume, and the controller's in its
// certificate state, one for each client of each Pocket ID it signed
// for. Once the TPM holds the key nothing reads them, and a copy of the disk
// would carry them, so `hq-host sign --provision` removes them.
func (m *Machine) FormerKeys(ctx context.Context, caller string) ([]string, error) {
	switch caller {
	case SignWeb:
		data, err := m.dataDir(ctx)
		if err != nil {
			return nil, err
		}
		path := filepath.Join(data, SignInKeyFile)
		if _, err := os.Lstat(path); errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		} else if err != nil {
			return nil, err
		}
		return []string{path}, nil
	case SignController:
		return filepath.Glob(runtime.PocketIDKeyFiles(m.ACME))
	}
	return nil, fmt.Errorf("there is no signer called %q", caller)
}
