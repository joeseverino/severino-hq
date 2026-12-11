package host

import (
	"os"
	"path/filepath"
)

// ClientKeyEnv tells a container what holds its client key for Pocket ID:
// ClientKeyInFile, or ClientKeyInTPM and the signer's socket.
const (
	ClientKeyEnv    = "SEVERINO_CLIENT_KEY"
	ClientKeyInFile = "file"
	ClientKeyInTPM  = "tpm:"
)

// ClientKey is what holds one container's client key, as the host's
// configuration chose it: a file in the container's own state, or this
// host's TPM through the signer socket in dir. Only ClientKeyOf makes one,
// and a container is always told: the zero value tells it an empty value,
// which it refuses, so a container never takes a file for an absent answer.
type ClientKey struct{ mode, dir string }

// ClientKeyOf is the key config chooses for the caller whose signer socket
// is in dir (SignWebDir or SignControllerDir).
func ClientKeyOf(config Config, dir string) ClientKey {
	if config.Signer == nil {
		return ClientKey{mode: ClientKeyInFile}
	}
	return ClientKey{mode: ClientKeyInTPM + filepath.Join(SignSocketTarget, SignSocketName), dir: dir}
}

// lend is the container's arguments: the mode, and the socket's directory
// where the TPM holds the key. A bind's source must exist, so a directory
// not there yet lends nothing, and the container says the signer is out of
// reach rather than keeping a key of its own.
func (k ClientKey) lend() []string {
	args := []string{"--env", ClientKeyEnv + "=" + k.mode}
	if info, err := os.Lstat(k.dir); k.dir != "" && err == nil && info.IsDir() {
		args = append(args, "--mount", readOnly(k.dir, SignSocketTarget))
	}
	return args
}
