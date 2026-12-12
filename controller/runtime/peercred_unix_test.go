//go:build linux || darwin

package runtime

import (
	"errors"
	"os"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// A caller that connects and says nothing holds a socket-activated service
// no longer than the bound ReadTimeoutOf sets: a read on the blocking
// descriptor systemd hands over ends with EAGAIN once the bound passes.
func TestAReadOnAHandedConnectionEndsAtItsBound(t *testing.T) {
	pair, err := unix.Socketpair(unix.AF_UNIX, unix.SOCK_STREAM, 0)
	if err != nil {
		t.Fatal(err)
	}
	accepted, caller := os.NewFile(uintptr(pair[0]), "accepted"), os.NewFile(uintptr(pair[1]), "caller")
	defer accepted.Close()
	defer caller.Close()
	raw, err := accepted.SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	if err := ReadTimeoutOf(raw, 50*time.Millisecond); err != nil {
		t.Fatal(err)
	}
	ended := make(chan error, 1)
	go func() {
		var failure error
		_ = raw.Read(func(fd uintptr) bool {
			_, failure = unix.Read(int(fd), make([]byte, 1))
			return true
		})
		ended <- failure
	}()
	select {
	case err := <-ended:
		if !errors.Is(err, unix.EAGAIN) {
			t.Errorf("a read with nothing sent ended with %v", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("a read with nothing sent is still waiting")
	}
}
