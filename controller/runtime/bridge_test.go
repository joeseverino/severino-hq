package runtime

import (
	"encoding/json"
	"errors"
	"go/parser"
	"go/token"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// socketDir is a directory only this account can enter, short enough for a
// Unix socket path on every platform the tests run on.
func socketDir(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp("", "hqb")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	if err := os.Chmod(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	return dir
}

// listen binds a socket the way HQ serves one: this account's, mode 0600.
func listen(t *testing.T, path string) *net.UnixListener {
	t.Helper()
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { listener.Close() })
	if err := os.Chmod(path, 0o600); err != nil {
		t.Fatal(err)
	}
	return listener
}

// served is a real HTTP server on a real Unix socket, answering as HQ would.
func served(t *testing.T, handler http.HandlerFunc) *SocketBridge {
	t.Helper()
	path := filepath.Join(socketDir(t), "bridge.sock")
	server := &http.Server{Handler: handler}
	go func(l net.Listener) { _ = server.Serve(l) }(listen(t, path))
	t.Cleanup(func() { server.Close() })
	return bridgeAt(t, path)
}

func bridgeAt(t *testing.T, path string) *SocketBridge {
	t.Helper()
	bridge, err := NewSocketBridge(path)
	if err != nil {
		t.Fatal(err)
	}
	bridge.Timeout = 5 * time.Second
	return bridge
}

func answer(body string) http.HandlerFunc {
	return func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, body)
	}
}

func refusedWith(t *testing.T, err error, want string) {
	t.Helper()
	if _, ok := errors.AsType[*BridgeError](err); !ok || !strings.Contains(err.Error(), want) {
		t.Fatalf("got %v, want a bridge error containing %q", err, want)
	}
}

// An answer that is not the contract's, or is too large or too late, is
// refused in words, and a payload past the limit is never sent.
func TestACallIsAnsweredAsTheContractSaysOrRefused(t *testing.T) {
	previous := MaxBridgeOutput
	MaxBridgeOutput = 8 << 10
	t.Cleanup(func() { MaxBridgeOutput = previous })
	long, _ := json.Marshal(Problem{Title: "Bad Request", Status: 400, Detail: strings.Repeat("x", 2*VerdictLimit)})
	for name, tc := range map[string]struct {
		status     int
		kind, body string
		stalls     bool
		want       string
	}{
		"not JSON at all":              {200, "application/json", "not json", false, "does not match the contract"},
		"a second document":            {200, "application/json", `{"ok": true} {}`, false, "trailing data"},
		"a field no contract declares": {200, "application/json", `{"ok": true, "undeclared": 1}`, false, "undeclared"},
		"another content type":         {200, "text/html", `{"ok": true}`, false, "not JSON"},
		"a problem":                    {400, "application/problem+json", `{"title": "Bad Request", "status": 400, "detail": "Unknown kind."}`, false, "bridge failed: Unknown kind."},
		"a refusal with no problem":    {503, "application/problem+json", "busy", false, "bridge failed: Service Unavailable"},
		"a problem without end":        {400, "application/problem+json", string(long), false, "bridge failed: xxx"},
		"a redirect":                   {302, "application/json", "", false, "bridge failed"},
		"more than a message holds":    {200, "application/json", strings.Repeat(" ", MaxBridgeOutput+1), false, "too much data"},
		"nothing":                      {0, "", "", true, "deadline"},
		"an answer that stops":         {200, "application/json", `{"ok": `, true, "deadline"},
	} {
		t.Run(name, func(t *testing.T) {
			b := served(t, func(w http.ResponseWriter, r *http.Request) {
				if tc.status != 0 {
					w.Header().Set("Content-Type", tc.kind)
					w.Header().Set("Location", "http://example.com/elsewhere")
					w.WriteHeader(tc.status)
					_, _ = io.WriteString(w, tc.body)
				}
				if tc.stalls && tc.status != 0 {
					_ = http.NewResponseController(w).Flush()
				}
				if tc.stalls {
					<-r.Context().Done()
				}
			})
			if tc.stalls {
				b.Timeout = 50 * time.Millisecond
			}
			_, err := b.GlancePlan(t.Context(), "example-controller")
			refusedWith(t, err, tc.want)
			if len(err.Error()) > VerdictLimit+len("bridge failed: ") {
				t.Errorf("the refusal is %d bytes", len(err.Error()))
			}
		})
	}
	sent := served(t, func(http.ResponseWriter, *http.Request) { t.Error("an oversized payload was sent") })
	refusedWith(t, sent.Inventory(t.Context(), "example-controller", Inventory{"adguard.rewrite": KindReport{Error: strings.Repeat("x", MaxBridgeOutput)}}), "payload is too large")
}

// Who may be called: only a socket this account can trust.

func TestASocketThisAccountCannotTrustIsRefused(t *testing.T) {
	uid := os.Geteuid()
	for name, tc := range map[string]struct {
		arrange func(t *testing.T, dir, path string) string
		want    string
	}{
		"no socket": {func(*testing.T, string, string) string { return "" }, "no socket at its path"},
		"no directory": {func(_ *testing.T, dir, _ string) string {
			return filepath.Join(dir, "absent", "bridge.sock")
		}, "directory is missing"},
		"a directory others can enter": {func(t *testing.T, dir, path string) string {
			listen(t, path)
			if err := os.Chmod(dir, 0o755); err != nil {
				t.Fatal(err)
			}
			return ""
		}, "open to another account"},
		"a directory the group can write": {func(t *testing.T, dir, path string) string {
			listen(t, path)
			if err := os.Chmod(dir, 0o720); err != nil {
				t.Fatal(err)
			}
			return ""
		}, "open to another account"},
		"a linked directory": {func(t *testing.T, dir, path string) string {
			listen(t, path)
			link := filepath.Join(socketDir(t), "link")
			if err := os.Symlink(dir, link); err != nil {
				t.Fatal(err)
			}
			return filepath.Join(link, "bridge.sock")
		}, "not a directory"},
		"a socket others can use": {func(t *testing.T, _, path string) string {
			listen(t, path)
			if err := os.Chmod(path, 0o666); err != nil {
				t.Fatal(err)
			}
			return ""
		}, "mode is not 0600"},
		"a link to a socket": {func(t *testing.T, dir, path string) string {
			listen(t, filepath.Join(dir, "real.sock"))
			if err := os.Symlink(filepath.Join(dir, "real.sock"), path); err != nil {
				t.Fatal(err)
			}
			return ""
		}, "not a socket"},
		"a file at the path": {func(t *testing.T, _, path string) string {
			if err := os.WriteFile(path, nil, 0o600); err != nil {
				t.Fatal(err)
			}
			return ""
		}, "not a socket"},
		"a path that is not clean": {func(t *testing.T, dir, path string) string {
			listen(t, path)
			return dir + "/./bridge.sock"
		}, "not an absolute, clean path"},
		"a socket nobody listens on": {func(t *testing.T, _, path string) string {
			listener := listen(t, path)
			listener.SetUnlinkOnClose(false)
			listener.Close()
			return ""
		}, "not listening"},
		"a relative path": {func(*testing.T, string, string) string { return "bridge.sock" }, "not an absolute, clean path"},
	} {
		t.Run(name, func(t *testing.T) {
			dir := socketDir(t)
			path := filepath.Join(dir, "bridge.sock")
			if other := tc.arrange(t, dir, path); other != "" {
				path = other
			}
			_, err := DialTrusted(path, uid)(t.Context(), "", "")
			refusedWith(t, err, tc.want)
			refusedWith(t, bridgeAt(t, path).Schedule(t.Context(), "example-controller"), tc.want)
		})
	}
}

func TestAnotherAccountsSocketIsRefused(t *testing.T) {
	dir := socketDir(t)
	path := filepath.Join(dir, "bridge.sock")
	listen(t, path)
	// The same files, asked about on behalf of an account that owns neither.
	_, err := DialTrusted(path, os.Geteuid()+1)(t.Context(), "", "")
	refusedWith(t, err, "directory belongs to another account")
}

// The peer is asked of the kernel on the connection itself, after the path
// was checked: a listener that is not this account is hung up on.
func TestThePeerIsThisAccountOrTheCallIsRefused(t *testing.T) {
	path := filepath.Join(socketDir(t), "bridge.sock")
	server := &http.Server{Handler: answer(`{"ok": true}`)}
	go func(l net.Listener) { _ = server.Serve(l) }(listen(t, path))
	t.Cleanup(func() { server.Close() })

	conn, err := DialTrusted(path, os.Geteuid())(t.Context(), "", "")
	if err != nil {
		t.Fatal(err)
	}
	if peer, err := PeerUID(conn); err != nil || peer != os.Geteuid() {
		t.Fatalf("peer %d %v", peer, err)
	}
	conn.Close()

	previous := readPeerUID
	t.Cleanup(func() { readPeerUID = previous })
	readPeerUID = func(net.Conn) (int, error) { return os.Geteuid() + 1, nil }
	refusedWith(t, bridgeAt(t, path).Schedule(t.Context(), "example-controller"), "answered by another account")
	readPeerUID = func(net.Conn) (int, error) { return 0, errors.New("unreadable") }
	refusedWith(t, bridgeAt(t, path).Schedule(t.Context(), "example-controller"), "answered by another account")
}

// HQ restarting replaces its socket; anything else in its place is refused.
func TestAReplacedSocketIsCheckedAgainOnEveryCall(t *testing.T) {
	path := filepath.Join(socketDir(t), "bridge.sock")
	first := &http.Server{Handler: answer(`{"ok": true}`)}
	go func(l net.Listener) { _ = first.Serve(l) }(listen(t, path))
	b := bridgeAt(t, path)
	if err := b.Schedule(t.Context(), "example-controller"); err != nil {
		t.Fatal(err)
	}
	first.Close()
	refusedWith(t, b.Schedule(t.Context(), "example-controller"), "no socket at its path")

	if err := os.WriteFile(path, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	refusedWith(t, b.Schedule(t.Context(), "example-controller"), "not a socket")
	os.Remove(path)

	second := &http.Server{Handler: answer(`{"ok": true}`)}
	go func(l net.Listener) { _ = second.Serve(l) }(listen(t, path))
	t.Cleanup(func() { second.Close() })
	if err := b.Schedule(t.Context(), "example-controller"); err != nil {
		t.Fatalf("HQ's new socket was refused: %v", err)
	}
}

func TestABridgeWithNoSocketNamedIsNotBuilt(t *testing.T) {
	_, err := NewSocketBridge("")
	refusedWith(t, err, "SEVERINO_BRIDGE_SOCKET")
}

// Nothing that reaches HQ may start a process: the bridge, the worker and the
// command that builds them import no way to.
func TestTheBridgeCannotStartAProcess(t *testing.T) {
	for _, file := range []string{"bridge.go", "bridge_socket.go", "worker.go", "sweep.go", "../cmd/hq-controller/main.go"} {
		parsed, err := parser.ParseFile(token.NewFileSet(), file, nil, parser.ImportsOnly)
		if err != nil {
			t.Fatal(err)
		}
		for _, spec := range parsed.Imports {
			if spec.Path.Value == `"os/exec"` {
				t.Errorf("%s imports os/exec", file)
			}
		}
	}
}
