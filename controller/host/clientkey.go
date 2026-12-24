package host

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
)

// ClientKeyEnv tells a container what holds its client key for Pocket ID:
// ClientKeyInFile, or ClientKeyInTPM and the signer's socket.
const (
	ClientKeyEnv    = "SEVERINO_CLIENT_KEY"
	ClientKeyInFile = "file"
	ClientKeyInTPM  = "tpm:"
)

// SignCallers are the callers of `hq-host sign`.
var SignCallers = []string{SignWeb, SignController}

// SignProbeOf is the probe's instance for caller (SignProbeUnit).
func SignProbeOf(caller string) string {
	return strings.Replace(SignProbeUnit, "@.", "@"+caller+".", 1)
}

// SignerOf is the account caller's signer runs as, which owns its key, and
// SignGroupOf the group alone admitted to caller's socket: both declared in
// sysusers.d/severino-hq.conf, and named in the units, as the layout test
// holds. TPMGroup is the group the TPM's device is opened by.
func SignerOf(caller string) string    { return "severino-hq-signer-" + caller }
func SignGroupOf(caller string) string { return "severino-hq-sign-" + caller }

const TPMGroup = "tss"

// SignAnswer is the one line `hq-host sign --serve` answers a request with: an
// assertion, or what an operator registers at Pocket ID and what holds the
// key; else why not, and the command on the host that fixes it when one does.
type SignAnswer struct {
	Assertion string          `json:"assertion,omitempty"`
	Issuer    string          `json:"issuer,omitempty"`
	Subject   string          `json:"subject,omitempty"`
	Audience  string          `json:"audience,omitempty"`
	Key       json.RawMessage `json:"key,omitempty"`
	HeldBy    string          `json:"held_by,omitempty"`
	Refused   string          `json:"refused,omitempty"`
	Command   string          `json:"command,omitempty"`
}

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

// lend tells a container the mode, and gives it, where the TPM holds the
// key, the socket's directory read-only and the group that may enter it.
// The directory is root's and its group is the tmpfiles rule's, which only
// root can change, so the group it names is the one its socket admits
// (SocketGroup=); one root's group owns is no caller's, and lends nothing.
// A bind's source must exist, so a directory not there yet lends nothing
// too, and the container says the signer is out of reach rather than keeping
// a key of its own.
func (k ClientKey) lend(to *container) {
	to.tell(ClientKeyEnv, k.mode)
	if k.dir == "" {
		return
	}
	info, err := os.Lstat(k.dir)
	if err != nil || !info.IsDir() {
		return
	}
	if group := info.Sys().(*syscall.Stat_t).Gid; group != 0 {
		to.groups = append(to.groups, strconv.FormatUint(uint64(group), 10))
		to.lend(readOnly(k.dir, SignSocketTarget))
	}
}
