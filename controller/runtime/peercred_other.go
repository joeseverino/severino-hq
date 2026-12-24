//go:build !linux && !darwin

package runtime

import (
	"errors"
	"syscall"
	"time"
)

// peerUIDOf has no answer here, so the bridge is refused: a peer that cannot
// be named is not trusted.
func peerUIDOf(syscall.RawConn) (int, error) {
	return 0, errors.New("peer credentials are not available on this platform")
}

// readTimeoutOf has no answer here, so a socket-activated request is refused.
func readTimeoutOf(syscall.RawConn, time.Duration) error {
	return errors.New("socket timeouts are not available on this platform")
}
