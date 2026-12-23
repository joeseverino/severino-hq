package hosttest

import (
	"net"
	"os"
	"path/filepath"
	"testing"

	"golang.org/x/sys/unix"
)

// Connection is a Unix socket connection the way systemd's
// StandardInput=socket hands it to a service: its accepted end, blocking,
// opened as standard input is, beside the caller's end.
func Connection(t testing.TB) (caller net.Conn, stdin *os.File) {
	t.Helper()
	must := func(err error) {
		if err != nil {
			t.Helper()
			t.Fatal(err)
		}
	}
	// Short, since a socket path is bounded at about a hundred bytes.
	dir, err := os.MkdirTemp("/tmp", "hq")
	must(err)
	t.Cleanup(func() { os.RemoveAll(dir) })
	listener, err := new(net.ListenConfig).Listen(t.Context(), "unix", filepath.Join(dir, "socket"))
	must(err)
	defer listener.Close()
	caller, err = new(net.Dialer).DialContext(t.Context(), "unix", listener.Addr().String())
	must(err)
	t.Cleanup(func() { caller.Close() })
	accepted, err := listener.Accept()
	must(err)
	defer accepted.Close()
	file, err := accepted.(*net.UnixConn).File()
	must(err)
	defer file.Close()
	// Fd leaves the descriptor blocking; a dup of it opened by NewFile is
	// not pollable, as os.Stdin is not.
	fd, err := unix.Dup(int(file.Fd()))
	must(err)
	stdin = os.NewFile(uintptr(fd), "stdin")
	t.Cleanup(func() { stdin.Close() })
	return caller, stdin
}
