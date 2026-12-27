package runtime

import (
	"context"
	"errors"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io/fs"
	"net"
	"os"
	"path/filepath"
)

// socketMode is the only mode a bridge socket is served with.
const socketMode fs.FileMode = 0o600

// DialTrusted dials the Unix socket at path for the account uid, and only a
// socket that account can trust: in a directory that is uid's own and closed
// to everyone else, itself uid's own socket with mode 0600 and not a link,
// and answered by a process the kernel reports as uid. Each refusal says
// which rule failed; none is retried another way.
func DialTrusted(path string, uid int) func(context.Context, string, string) (net.Conn, error) {
	return DialActivated(path, uid, uid)
}

// SocketActivator is the account the kernel reports at the other end of a
// socket systemd bound and handed to its service: the peer of a connection
// is whoever called listen, which socket activation makes systemd itself.
const SocketActivator = 0

// DialActivated is DialTrusted for a socket answered by a process the kernel
// reports as peer: SocketActivator for one systemd bound for its service,
// which no account but root can have bound. systemd owns the node it binds
// and gives it the unit's SocketMode, so for another peer the node's owner
// and mode say nothing: uid's closed directory is the boundary, and the
// peer the connection reads proves who bound it.
func DialActivated(path string, uid, peer int) func(context.Context, string, string) (net.Conn, error) {
	return dialAnswered(path, uid, peer, PeerUID)
}

// dialAnswered is DialActivated with peerOf naming who answers a connection,
// since a test cannot bind a socket as another account.
func dialAnswered(
	path string, uid, peer int, peerOf func(net.Conn) (int, error),
) func(context.Context, string, string) (net.Conn, error) {
	return func(ctx context.Context, _, _ string) (net.Conn, error) {
		if err := trustedSocket(path, uid, peer == uid); err != nil {
			return nil, err
		}
		conn, err := (&net.Dialer{}).DialContext(ctx, "unix", path)
		if err != nil {
			if ctx.Err() != nil {
				return nil, err
			}
			return nil, &BridgeError{"HQ is not listening on the bridge socket"}
		}
		// The path was checked before the connection existed; the peer is
		// checked on the connection itself, so a socket swapped in between
		// is still answered by uid or refused.
		answered, err := peerOf(conn)
		if err != nil || answered != peer {
			conn.Close()
			return nil, &BridgeError{"the bridge socket is answered by another account"}
		}
		return conn, nil
	}
}

func trustedSocket(path string, uid int, owned bool) error {
	if !filepath.IsAbs(path) || filepath.Clean(path) != path {
		return &BridgeError{"the bridge socket path is not an absolute, clean path"}
	}
	directory, err := os.Lstat(filepath.Dir(path))
	if err != nil {
		return &BridgeError{"HQ is not serving the bridge: its socket directory is missing"}
	}
	if !directory.IsDir() {
		return &BridgeError{"the bridge socket's directory is not a directory"}
	}
	if owner, _, ok := hostcore.Ownership(directory); !ok || owner != uid {
		return &BridgeError{"the bridge socket's directory belongs to another account"}
	}
	if directory.Mode().Perm()&0o077 != 0 {
		return &BridgeError{"the bridge socket's directory is open to another account"}
	}
	socket, err := os.Lstat(path)
	if errors.Is(err, fs.ErrNotExist) {
		return &BridgeError{"HQ is not serving the bridge: no socket at its path"}
	}
	if err != nil {
		return &BridgeError{"the bridge socket could not be examined"}
	}
	if socket.Mode().Type() != fs.ModeSocket {
		return &BridgeError{"the bridge socket path is not a socket"}
	}
	if !owned {
		return nil
	}
	if owner, _, ok := hostcore.Ownership(socket); !ok || owner != uid {
		return &BridgeError{"the bridge socket belongs to another account"}
	}
	if socket.Mode().Perm() != socketMode {
		return &BridgeError{"the bridge socket's mode is not 0600"}
	}
	return nil
}

// PeerUID is the uid of the process at the other end of a Unix connection
// (peerUIDOf).
func PeerUID(conn net.Conn) (int, error) {
	unix, ok := conn.(*net.UnixConn)
	if !ok {
		return 0, errors.New("not a Unix connection")
	}
	raw, err := unix.SyscallConn()
	if err != nil {
		return 0, err
	}
	return peerUIDOf(raw)
}
