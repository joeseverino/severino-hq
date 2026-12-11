//go:build !linux && !darwin

package runtime

import (
	"errors"
	"syscall"
	"time"
)

// PeerUIDOf has no answer here, so the bridge is refused: a peer that cannot
// be named is not trusted.
func PeerUIDOf(syscall.RawConn) (int, error) {
	return 0, errors.New("peer credentials are not available on this platform")
}

// ReadTimeoutOf has no answer here, so a socket-activated request is refused.
func ReadTimeoutOf(syscall.RawConn, time.Duration) error {
	return errors.New("socket timeouts are not available on this platform")
}
