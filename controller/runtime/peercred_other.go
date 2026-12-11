//go:build !linux && !darwin

package runtime

import (
	"errors"
	"syscall"
)

// PeerUIDOf has no answer here, so the bridge is refused: a peer that cannot
// be named is not trusted.
func PeerUIDOf(syscall.RawConn) (int, error) {
	return 0, errors.New("peer credentials are not available on this platform")
}

// LocalPathOf has no answer here, so a socket-activated request is refused.
func LocalPathOf(syscall.RawConn) (string, error) {
	return "", errors.New("socket addresses are not available on this platform")
}
