package providers

import (
	"bufio"
	"context"
	"net"
	"strings"
	"testing"
)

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
		sent := make(chan string, 1)
		dial := func(context.Context, string) (net.Conn, error) {
			client, server := net.Pipe()
			go func() {
				defer server.Close()
				line, _ := bufio.NewReader(server).ReadString('\n')
				sent <- line
				_, _ = server.Write([]byte(test.answer))
			}()
			return client, nil
		}
		err := unitSocket{path: "/run/example.sock", machine: estateMachine, dial: dial}.Act(t.Context(), estateMachine, "stop", "web.service")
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
