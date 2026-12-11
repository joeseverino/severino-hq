//go:build linux || darwin

package runtime

import (
	"errors"
	"syscall"

	"golang.org/x/sys/unix"
)

// LocalPathOf is the path of the listening Unix socket a connection was
// accepted on, as the kernel recorded it, which the peer cannot choose.
func LocalPathOf(raw syscall.RawConn) (string, error) {
	var address unix.Sockaddr
	var failure error
	if err := raw.Control(func(fd uintptr) { address, failure = unix.Getsockname(int(fd)) }); err != nil {
		return "", err
	}
	if failure != nil {
		return "", failure
	}
	local, ok := address.(*unix.SockaddrUnix)
	if !ok {
		return "", errors.New("not a Unix socket")
	}
	return local.Name, nil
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
