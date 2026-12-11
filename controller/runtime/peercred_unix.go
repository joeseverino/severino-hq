//go:build linux || darwin

package runtime

import (
	"errors"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

// ReadTimeoutOf bounds each read on a connection the process was handed as
// a blocking descriptor, where Go's deadlines do not reach (SO_RCVTIMEO).
func ReadTimeoutOf(raw syscall.RawConn, limit time.Duration) error {
	bound := unix.NsecToTimeval(limit.Nanoseconds())
	var failure error
	if err := raw.Control(func(fd uintptr) {
		failure = unix.SetsockoptTimeval(int(fd), unix.SOL_SOCKET, unix.SO_RCVTIMEO, &bound)
	}); err != nil {
		return err
	}
	return failure
}

// unixSocket refuses a descriptor that is not a Unix socket, since the peer
// credential a kernel gives for any other names no account.
func unixSocket(fd int) error {
	address, err := unix.Getsockname(fd)
	if err != nil {
		return err
	}
	if _, local := address.(*unix.SockaddrUnix); !local {
		return errors.New("not a Unix socket")
	}
	return nil
}
