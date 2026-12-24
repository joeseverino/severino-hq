package providers

import (
	"bufio"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// lineService answers each request on a Unix socket of its own as said, and
// hands on what it was sent.
func lineService(t *testing.T, said string) (path string, sent chan string) {
	t.Helper()
	// A Unix socket's path is short, where a test's own directory is long.
	dir := must(os.MkdirTemp("/tmp", "hq"))
	t.Cleanup(func() { os.RemoveAll(dir) })
	path, sent = filepath.Join(dir, "line.sock"), make(chan string, 8)
	listener := must(new(net.ListenConfig).Listen(t.Context(), "unix", path))
	t.Cleanup(func() { listener.Close() })
	go func() {
		for conn, err := listener.Accept(); err == nil; conn, err = listener.Accept() {
			line, _ := bufio.NewReader(conn).ReadString('\n')
			sent <- line
			_, _ = conn.Write([]byte(said))
			conn.Close()
		}
	}()
	return path, sent
}

// The socket is sent one line and answers one result. An answer two readers
// could read differently is no result.
func TestTheUnitSocketSendsOneLineAndReadsItsResult(t *testing.T) {
	for name, test := range map[string]struct {
		answer string
		done   bool
		says   string
	}{
		"done":                   {`{"outcome":"done","verb":"stop","unit":"web.service"}`, true, ""},
		"refused":                {`{"outcome":"refused","reason":"web.service does not start web"}`, false, "does not start web"},
		"a name given twice":     {`{"outcome":"refused","outcome":"done"}`, false, ""},
		"a name in another case": {`{"Outcome":"done"}`, false, ""},
		"trailing data":          {`{"outcome":"done"}]`, false, ""},
		"a second result":        {`{"outcome":"done"}{"outcome":"refused"}`, false, ""},
	} {
		path, sent := lineService(t, test.answer)
		err := unitSocket{path: path, machine: estateMachine}.Act(t.Context(), estateMachine, "stop", "web.service")
		if (err == nil) != test.done || err != nil && !strings.Contains(err.Error(), test.says) {
			t.Errorf("%s: %v", name, err)
		}
		if line := <-sent; line != "stop web.service\n" {
			t.Errorf("sent %q", line)
		}
	}
}

func TestTheUnitSocketReachesOnlyTheControllersMachine(t *testing.T) {
	e := newEstate(t)
	if e.controller().unitControl() != nil {
		t.Fatal("a run given no socket reaches units")
	}
	e.env.UnitSocket = "/run/example.sock"
	control := e.controller().unitControl()
	if !control.Reaches(estateMachine) || control.Reaches("example-edge") || control.Reaches("") {
		t.Fatal("the socket reaches another machine, or not its own")
	}
}
