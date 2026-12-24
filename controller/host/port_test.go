package host

import (
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
)

// waitingWeb is a web that waits for its listener in the directory it
// returns, and does with the descriptor it is sent what take does, which is
// whether it says it answers for HQ before it closes the connection.
func waitingWeb(t *testing.T, take func(fd int) bool) string {
	t.Helper()
	// Short, since a socket path is bounded at about a hundred bytes.
	dir, err := os.MkdirTemp("/tmp", "hq")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	waiting, err := new(net.ListenConfig).Listen(t.Context(), "unix", filepath.Join(dir, handoffSocket))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { waiting.Close() })
	go func() {
		conn, err := waiting.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		rights := make([]byte, syscall.CmsgSpace(4))
		_, n, _, _, err := conn.(*net.UnixConn).ReadMsgUnix(make([]byte, 1), rights)
		if err != nil {
			return
		}
		messages, _ := syscall.ParseSocketControlMessage(rights[:n])
		for _, message := range messages {
			fds, _ := syscall.ParseUnixRights(&message)
			for _, fd := range fds {
				if take(fd) {
					_, _ = conn.Write([]byte{1})
				}
			}
		}
	}()
	return dir
}

// boundPort is a listener as systemd holds it, and the address it listens at.
func boundPort(t *testing.T) (Listener, string) {
	t.Helper()
	bound, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { bound.Close() })
	raw, err := bound.(*net.TCPListener).SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	var fd int
	var failure error
	if err := errors.Join(raw.Control(func(held uintptr) { fd, failure = syscall.Dup(int(held)) }), failure); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { syscall.Close(fd) })
	return Listener(fd), bound.Addr().String()
}

// A request that comes while no web serves is answered by the web the port is
// handed to, and the port stays as each web's event loop needs it, never
// blocking.
func TestARequestWaitsForTheWebHQsPortIsHandedTo(t *testing.T) {
	port, address := boundPort(t)
	waits, err := new(net.Dialer).DialContext(t.Context(), "tcp", address)
	if err != nil {
		t.Fatal(err)
	}
	defer waits.Close()
	dir := waitingWeb(t, func(fd int) bool {
		file := os.NewFile(uintptr(fd), "listener")
		defer file.Close()
		serving, err := net.FileListener(file)
		if err != nil {
			t.Error(err)
			return false
		}
		defer serving.Close()
		if conn, err := serving.Accept(); err != nil {
			t.Error(err)
		} else {
			_, _ = io.WriteString(conn, "answered")
			conn.Close()
		}
		return true
	})

	if err := port.Hand(t.Context(), dir, os.Getuid()); err != nil {
		t.Fatal(err)
	}

	if answer, err := io.ReadAll(waits); err != nil || string(answer) != "answered" {
		t.Errorf("the request that waited was answered %q (%v)", answer, err)
	}
	flags, _, errno := syscall.Syscall(syscall.SYS_FCNTL, uintptr(port), syscall.F_GETFL, 0)
	if errno != 0 || flags&syscall.O_NONBLOCK == 0 {
		t.Errorf("the port turned blocking for every web on it: %v", errno)
	}
}

// The port is sent to HQ's account alone, and only a web that says it answers
// for HQ took it.
func TestHQsPortGoesToHQsAccountAlone(t *testing.T) {
	port, _ := boundPort(t)
	refuses := waitingWeb(t, func(fd int) bool { syscall.Close(fd); return false })
	if err := port.Hand(t.Context(), refuses, os.Getuid()); err == nil {
		t.Error("a web that refused the port is taken to serve on it")
	}
	dir := waitingWeb(t, func(int) bool { t.Error("another account was sent HQ's port"); return false })
	if err := port.Hand(t.Context(), dir, os.Getuid()+1); err == nil || !strings.Contains(err.Error(), "not HQ's account") {
		t.Errorf("sent to another account: %v", err)
	}
	if err := port.Hand(t.Context(), t.TempDir(), os.Getuid()); err == nil {
		t.Error("sent to a web that waits for nothing")
	}
}

func TestOnlyTheListenerSystemdHandedThisProcessIsTaken(t *testing.T) {
	mine := strconv.Itoa(os.Getpid())
	for name, env := range map[string]map[string]string{
		"nothing handed":            {},
		"another process's":         {"LISTEN_PID": mine + "0", "LISTEN_FDS": "1"},
		"more than HQ's one socket": {"LISTEN_PID": mine, "LISTEN_FDS": "2"},
	} {
		if _, err := HeldListener(func(name string) string { return env[name] }); err == nil {
			t.Errorf("%s: taken as HQ's port", name)
		}
	}
}
