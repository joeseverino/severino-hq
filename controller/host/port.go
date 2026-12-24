package host

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// HQ's port is systemd's: WebSocketUnit binds it from boot to shutdown and
// hands the one listening socket to `hq-host run-web`, which hands it to a web
// container once that container is healthy, as HAProxy's seamless reload and
// nginx's binary upgrade hand theirs on. A request that comes while no web
// serves waits in the kernel's queue.
//
// Its security properties:
//   - No process of root's accepts a connection or reads a request: run-web
//     holds the listener and only sends it on.
//   - The directory it is sent through is declared (tmpfiles), is in one that
//     is root's alone and is mounted in that container alone, so the
//     controller, which runs as the same account, cannot reach it. Root enters
//     it by its group, with no capability.
//   - The web takes one listener, only from a peer the kernel names as root,
//     and only a listening TCP socket (hq/config/serve.py handed), and root
//     sends it only to a peer the kernel names as HQ's account.
//   - No socket of HQ's sets SO_REUSEPORT, so no other process of HQ's
//     account can take a share of the port.
const (
	// systemdListener is the first descriptor systemd hands a service
	// (sd_listen_fds(3), SD_LISTEN_FDS_START).
	systemdListener = 3
	// handoffSocket is where a web waits for its listener, in the directory it
	// is given, and handoffEnv the variable that tells it where
	// (hq/config/serve.py HANDOFF).
	handoffSocket = "listener.sock"
	handoffEnv    = "SEVERINO_HANDED_LISTENER"
	// handBound is how long a healthy web may take to serve what it is handed.
	handBound = 10 * time.Second
)

// Listener is HQ's listening socket, as a descriptor alone: an os.File may
// turn it blocking when asked for it (File.Fd), a mode every web serving on
// the socket shares.
type Listener int

// HeldListener is the one listener systemd handed this process, kept from
// every program it runs.
func HeldListener(getenv func(string) string) (Listener, error) {
	if getenv("LISTEN_PID") != strconv.Itoa(os.Getpid()) || getenv("LISTEN_FDS") != "1" {
		return 0, errors.New("systemd handed this process no listener: " + WebSocketUnit + " holds HQ's port, and starts with the unit that runs this")
	}
	syscall.CloseOnExec(systemdListener)
	return systemdListener, nil
}

// Again starts this process again as program, which takes the listener as
// this one did, and returns only where it could not. SIGHUP is ignored until
// that program listens for it, since its default would end it.
func (l Listener) Again(program *hostcore.Cmd) error {
	signal.Ignore(syscall.SIGHUP)
	if _, _, errno := syscall.Syscall(syscall.SYS_FCNTL, uintptr(l), syscall.F_SETFD, 0); errno != 0 {
		return errno
	}
	err := program.Exec()
	syscall.CloseOnExec(int(l))
	return err
}

// Hand sends the listener to the web waiting in dir, which runs as uid, and
// returns once it serves on it, which it says by closing the connection
// (hq/config/serve.py take).
func (l Listener) Hand(ctx context.Context, dir string, uid int) error {
	ctx, cancel := context.WithTimeout(ctx, handBound)
	defer cancel()
	dialed, err := new(net.Dialer).DialContext(ctx, "unix", filepath.Join(dir, handoffSocket))
	if err != nil {
		return fmt.Errorf("the web waits for no listener: %w", err)
	}
	defer dialed.Close()
	// The directory is that account's, which could put a link to another's
	// socket there.
	if peer, err := runtime.PeerUID(dialed); err != nil || peer != uid {
		return errors.Join(errors.New("what waits for the listener is not HQ's account"), err)
	}
	conn, _ := dialed.(*net.UnixConn)
	deadline, _ := ctx.Deadline()
	if err := conn.SetDeadline(deadline); err != nil {
		return err
	}
	if _, _, err := conn.WriteMsgUnix([]byte{0}, syscall.UnixRights(int(l)), nil); err != nil {
		return fmt.Errorf("the listener was not sent: %w", err)
	}
	if _, err := conn.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
		return fmt.Errorf("the web did not serve on the listener it was sent: %w", err)
	}
	return nil
}
