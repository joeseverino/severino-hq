package runtime

import (
	"errors"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
)

func nonblocking(t *testing.T, file *os.File) bool {
	t.Helper()
	flags, err := unix.FcntlInt(file.Fd(), unix.F_GETFL, 0)
	if err != nil {
		t.Fatal(err)
	}
	return flags&unix.O_NONBLOCK != 0
}

// Reading the peer leaves the connection as systemd handed it, so a request
// that arrives after the check is still waited for and read.
func TestAdmittingASocketLeavesItBlockingForTheRequest(t *testing.T) {
	caller, stdin := hosttest.Connection(t)
	if nonblocking(t, stdin) {
		t.Fatal("the connection was not handed over blocking")
	}
	if err := (LineCallers{Accounts: []int{os.Getuid()}}).admit(stdin); err != nil {
		t.Fatal(err)
	}
	if nonblocking(t, stdin) {
		t.Fatal("reading the peer made the connection nonblocking")
	}
	in := &firstRead{File: stdin, started: make(chan struct{})}
	read := make(chan string)
	go func() {
		line, err := readLine(in)
		if err != nil {
			t.Error(err)
		}
		read <- line
	}()
	<-in.started
	if _, err := caller.Write([]byte("example request\n")); err != nil {
		t.Fatal(err)
	}
	if line := <-read; line != "example request" {
		t.Fatalf("read %q", line)
	}
}

// firstRead says when its reader first asks for the request, so the request
// can be written after the read has begun.
type firstRead struct {
	*os.File
	started chan struct{}
	once    sync.Once
}

func (r *firstRead) Read(p []byte) (int, error) {
	r.once.Do(func() { close(r.started) })
	return r.File.Read(p)
}

// A caller that connects and says nothing holds a socket-activated service
// no longer than the bound readTimeoutOf sets: a read on the blocking
// descriptor systemd hands over ends with EAGAIN once the bound passes.
func TestAReadOnAHandedConnectionEndsAtItsBound(t *testing.T) {
	_, stdin := hosttest.Connection(t)
	raw, err := stdin.SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	if err := readTimeoutOf(raw, 50*time.Millisecond); err != nil {
		t.Fatal(err)
	}
	ended := make(chan error, 1)
	go func() {
		_, err := stdin.Read(make([]byte, 1))
		ended <- err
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

// Only a caller that says so is asked over anything but a socket.
func TestAnInputThatIsNoSocketIsReadOnlyWhereItsCarrierAdmits(t *testing.T) {
	for _, carried := range []bool{true, false} {
		line, err := LineCallers{Accounts: []int{os.Getuid()}, Carried: carried}.Request(strings.NewReader("example request"))
		if (err == nil) != carried || (line != "") != carried {
			t.Errorf("carried %v: %q, %v", carried, line, err)
		}
	}
}
