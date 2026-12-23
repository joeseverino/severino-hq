package runtime

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/coder/websocket"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
)

// What the Worker's Hub sends for one verified GitHub delivery (worker/src/
// hub.ts InboundEvent): the X-GitHub-Event header and the X-GitHub-Delivery
// GUID and repository GitHub's docs show.
const pushEvent = `{"provider":"github_app","event":"push","subject":"octo-org/octo-repo",` +
	`"delivery_id":"72d3162e-cc78-11e3-81ab-4c9367dc0958","received_at":"2026-01-15T12:00:00.000Z"}`

const socketToken = "example-socket-token"

// The Hub's opening to a listener it cannot resume (worker/src/hub.ts Opening).
const unresumed = `{"last_event_id":0,"resumed":false}`

// asLogged is an event as the Hub sends it, under its id in the log.
func asLogged(id int, arrival string) []byte {
	return fmt.Appendf(nil, `{"id":%d,"arrival":%s}`, id, arrival)
}

// opened sends the Hub's opening, then each message, then holds the
// connection until the listener leaves or drop closes.
func opened(opening string, drop <-chan struct{}, messages ...[]byte) func(context.Context, *websocket.Conn) {
	return sent(drop, append([][]byte{[]byte(opening)}, messages...)...)
}

// hub is the Worker's socket as a listener meets it: the bearer checked
// before the upgrade, then each connection handed to serve.
type hub struct {
	*httptest.Server
	// dialed counts each upgrade, refused or not; presented is the
	// Last-Event-ID each names, empty for none.
	dialed    chan struct{}
	presented chan string
	pinged    chan struct{}
	// pong is whether a ping is answered.
	pong  bool
	serve func(context.Context, *websocket.Conn)
}

func newHub(t *testing.T, serve func(context.Context, *websocket.Conn)) *hub {
	t.Helper()
	w := &hub{dialed: make(chan struct{}, 64), presented: make(chan string, 64), pinged: make(chan struct{}, 64), pong: true, serve: serve}
	w.Server = httptest.NewTLSServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		select {
		case w.dialed <- struct{}{}:
		default:
		}
		select {
		case w.presented <- r.Header.Get("Last-Event-ID"):
		default:
		}
		if r.Header.Get("Authorization") != "Bearer "+socketToken {
			rw.WriteHeader(http.StatusUnauthorized)
			return
		}
		conn, err := websocket.Accept(rw, r, &websocket.AcceptOptions{OnPingReceived: func(context.Context, []byte) bool {
			select {
			case w.pinged <- struct{}{}:
			default:
			}
			return w.pong
		}})
		if err != nil {
			return
		}
		defer func() { _ = conn.CloseNow() }()
		// A listener sends nothing, so this read returns only as the socket
		// ends, and answers each ping meanwhile.
		ctx := conn.CloseRead(r.Context())
		w.serve(ctx, conn)
	}))
	t.Cleanup(w.Close)
	return w
}

// holding opens each connection and keeps it until the listener leaves.
var holding = opened(unresumed, nil)

// hq is the bridge as the listener reaches it, answering every events call
// and handing each batch to the test.
func hq(t *testing.T) (*SocketBridge, chan InboundBatch) {
	t.Helper()
	batches := make(chan InboundBatch, 64)
	bridge := served(t, func(rw http.ResponseWriter, r *http.Request) {
		var batch InboundBatch
		data, _ := io.ReadAll(r.Body)
		if r.URL.Path != "/events" || json.Unmarshal(data, &batch) != nil {
			http.Error(rw, "not an events call", http.StatusBadRequest)
			return
		}
		select {
		case batches <- batch:
		default:
		}
		rw.Header().Set("Content-Type", "application/json")
		_, _ = rw.Write([]byte(`{"ok":true}`))
	})
	return bridge, batches
}

func listenerFor(t *testing.T, w *hub, bridge *SocketBridge) *Listener {
	t.Helper()
	connection := connections.Connection{Ref: "events", Provider: string(ConnectionProviderCloudflareEvents),
		APIToken: &connections.APIToken{URL: "wss" + strings.TrimPrefix(w.URL, "https"), APIToken: secret.New(socketToken)}}
	listener, err := NewListener(connection, w.Client(), bridge.Events, slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	listener.Jitter = func(time.Duration) time.Duration { return 0 }
	return listener
}

// run starts the listener and stops it when the test ends.
func run(t *testing.T, listener *Listener) {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); listener.Run(ctx) }()
	t.Cleanup(func() { cancel(); <-done })
}

func next[T any](t *testing.T, from <-chan T, what string) T {
	t.Helper()
	select {
	case value := <-from:
		return value
	case <-time.After(10 * time.Second):
		t.Fatalf("no %s", what)
		panic("unreachable")
	}
}

func TestAnEventIsOneEventsCallFromTheWorkerSource(t *testing.T) {
	bridge, batches := hq(t)
	w := newHub(t, opened(unresumed, nil, asLogged(1, pushEvent)))
	run(t, listenerFor(t, w, bridge))

	if first := next(t, batches, "batch on connecting"); !first.Reconnected || len(first.Events) != 0 {
		t.Fatalf("the first batch is %+v, not a reconnect", first)
	}
	batch := next(t, batches, "batch of the event")
	if batch.Source != InboundSourceWorker || batch.Reconnected || len(batch.Events) != 1 {
		t.Fatalf("the event arrived as %+v", batch)
	}
	if event := batch.Events[0]; event.Provider != InboundProviderGitHubApp || event.Event != "push" ||
		event.Subject != "octo-org/octo-repo" || event.DeliveryID != "72d3162e-cc78-11e3-81ab-4c9367dc0958" {
		t.Errorf("the event was posted as %+v", event)
	}
}

// Events heard within the window the first one opens are one batch, told as it ends.
func TestABurstOfEventsIsOneBatch(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		burst, began := NewBurst(), time.Now()
		for range 5 {
			burst.Add(InboundArrival{})
			time.Sleep(BurstWindow / 10)
		}
		<-burst.Due()
		if waited, batch := time.Since(began), burst.Take(); waited != BurstWindow || len(batch) != 5 || burst.Held() {
			t.Errorf("a burst of 5 was told as %d events after %s", len(batch), waited)
		}
	})
}

func TestOnlyEventsHQReadsArePosted(t *testing.T) {
	bridge, batches := hq(t)
	burst := [][]byte{
		asLogged(1, pushEvent),
		// Neither HQ's provider nor the contract's shape: dropped, never posted.
		asLogged(2, strings.Replace(pushEvent, "github_app", "example", 1)),
		asLogged(3, `{"body":{"commits":[]}}`),
		asLogged(4, pushEvent),
	}
	w := newHub(t, opened(unresumed, nil, burst...))
	run(t, listenerFor(t, w, bridge))

	next(t, batches, "batch on connecting")
	var posted []InboundArrival
	for len(posted) < 2 {
		posted = append(posted, next(t, batches, "batch of the events").Events...)
	}
	for _, event := range posted {
		if event.Provider != InboundProviderGitHubApp || event.Event != "push" {
			t.Errorf("posted %+v, want only each push", event)
		}
	}
}

func TestADroppedSocketReconnectsAndHQReadsAgainEachTime(t *testing.T) {
	bridge, batches := hq(t)
	// Each connection is dropped as soon as the Hub has opened it.
	w := newHub(t, opened(unresumed, dropped()))
	run(t, listenerFor(t, w, bridge))

	for range 3 {
		next(t, w.dialed, "dial")
		if batch := next(t, batches, "batch on connecting"); !batch.Reconnected {
			t.Fatalf("a connection began with %+v, not a reconnect", batch)
		}
	}
}

func TestAnAnsweredSocketIsPingedAndHeardAsAHeartbeat(t *testing.T) {
	bridge, batches := hq(t)
	w := newHub(t, holding)
	listener := listenerFor(t, w, bridge)
	listener.Ping, listener.Burst.Heartbeat = 10*time.Millisecond, 50*time.Millisecond
	run(t, listener)

	next(t, batches, "batch on connecting")
	for range 3 {
		next(t, w.pinged, "ping")
	}
	if batch := next(t, batches, "heartbeat"); batch.Reconnected || len(batch.Events) != 0 || batch.Source != InboundSourceWorker {
		t.Errorf("the heartbeat was %+v", batch)
	}
}

func TestAnUnansweredPingEndsTheConnectionWithNoHeartbeat(t *testing.T) {
	bridge, batches := hq(t)
	w := newHub(t, holding)
	w.pong = false
	listener := listenerFor(t, w, bridge)
	listener.Ping, listener.PongWait = 10*time.Millisecond, 10*time.Millisecond
	run(t, listener)

	for range 2 {
		next(t, w.dialed, "dial")
		if batch := next(t, batches, "batch on connecting"); !batch.Reconnected {
			t.Fatalf("a heartbeat was posted while pings went unanswered: %+v", batch)
		}
	}
}

func TestTheTokenGoesOnlyToAWSSAddress(t *testing.T) {
	for _, address := range []string{"ws://events.example.com/socket", "https://events.example.com/socket", "wss:///socket"} {
		connection := connections.Connection{Provider: string(ConnectionProviderCloudflareEvents),
			APIToken: &connections.APIToken{URL: address, APIToken: secret.New(socketToken)}}
		if _, err := NewListener(connection, http.DefaultClient, nil, nil); err == nil {
			t.Errorf("a listener would send its token to %s", address)
		}
	}
}

// Each text is held to the contract's bounds by its length in characters, so
// a name HQ would store whole is never refused, and one it would refuse
// never reaches it.
func TestAnEventIsHeldToTheContractsBounds(t *testing.T) {
	with := func(member string, value any) []byte {
		var event map[string]any
		if err := json.Unmarshal([]byte(pushEvent), &event); err != nil {
			t.Fatal(err)
		}
		event[member] = value
		data, _ := json.Marshal(event)
		return data
	}
	values := func(count, length int) map[string]string {
		fact := map[string]string{}
		for i := range count {
			fact[strconv.Itoa(i)] = strings.Repeat("é", length)
		}
		return fact
	}
	for _, kept := range [][]byte{
		with("subject", strings.Repeat("é", 255)), with("subject", ""), with("fact", values(12, 512)),
	} {
		if _, err := ReadArrival(kept); err != nil {
			t.Errorf("%s refused: %v", kept, err)
		}
	}
	for _, refused := range [][]byte{
		with("subject", strings.Repeat("a", 256)), with("event", strings.Repeat("a", 121)),
		with("delivery_id", strings.Repeat("a", 129)), with("about", strings.Repeat("a", 256)),
		with("fact", values(13, 1)), with("fact", values(1, 513)),
		with("fact", map[string]string{strings.Repeat("a", 65): ""}),
	} {
		if _, err := ReadArrival(refused); err == nil {
			t.Errorf("%.80s... is read", refused)
		}
	}
}

// A listener presents the id of the last event HQ took, and a Hub that sends
// what followed it is not asked to make HQ read again; one whose log no
// longer holds it is, and the listener then holds the newest id it named.
func TestAReconnectResumesAfterTheLastEventHQTook(t *testing.T) {
	bridge, batches := hq(t)
	// Each of the first three connections is dropped once HQ has its posts,
	// which a heartbeat after them says, as posts follow one another.
	drops := []chan struct{}{make(chan struct{}), make(chan struct{}), make(chan struct{})}
	var dials atomic.Int32
	w := newHub(t, nil)
	w.serve = func(ctx context.Context, conn *websocket.Conn) {
		switch dials.Add(1) {
		case 1:
			opened(unresumed, drops[0], asLogged(7, pushEvent))(ctx, conn)
		case 2:
			opened(`{"last_event_id":9,"resumed":true}`, drops[1], asLogged(8, pushEvent), asLogged(9, pushEvent))(ctx, conn)
		case 3:
			opened(`{"last_event_id":12,"resumed":false}`, drops[2])(ctx, conn)
		default:
			holding(ctx, conn)
		}
	}
	listener := listenerFor(t, w, bridge)
	listener.Burst.Heartbeat = 10 * time.Millisecond
	run(t, listener)

	if presented := next(t, w.presented, "first dial"); presented != "0" {
		t.Fatalf("a listener that heard nothing presented %q", presented)
	}
	if first := next(t, batches, "batch on connecting"); !first.Reconnected {
		t.Fatalf("a first connection began with %+v, not a read", first)
	}
	if batch := events(t, batches); len(batch.Events) != 1 {
		t.Fatalf("the event arrived as %+v", batch)
	}
	heartbeat(t, batches)
	close(drops[0])

	if presented := next(t, w.presented, "second dial"); presented != "7" {
		t.Fatalf("the reconnect presented %q, not the event HQ took", presented)
	}
	if batch := events(t, batches); len(batch.Events) != 2 {
		t.Fatalf("the missed events arrived as %+v", batch)
	}
	heartbeat(t, batches)
	close(drops[1])

	if presented := next(t, w.presented, "third dial"); presented != "9" {
		t.Fatalf("the reconnect presented %q, not the last event HQ took", presented)
	}
	if batch := events(t, batches); !batch.Reconnected {
		t.Fatalf("a connection the Hub could not resume began with %+v, not a read", batch)
	}
	heartbeat(t, batches)
	close(drops[2])
	if presented := next(t, w.presented, "fourth dial"); presented != "12" {
		t.Fatalf("after reading again the reconnect presented %q, not the newest id the Hub named", presented)
	}
}

// events is the next batch that holds events or asks HQ to read again, past
// any heartbeats.
func events(t *testing.T, batches <-chan InboundBatch) InboundBatch {
	t.Helper()
	for {
		if batch := next(t, batches, "batch"); batch.Reconnected || len(batch.Events) > 0 {
			return batch
		}
	}
}

// heartbeat waits for a heartbeat, which follows every post before it.
func heartbeat(t *testing.T, batches <-chan InboundBatch) {
	t.Helper()
	if batch := next(t, batches, "heartbeat"); batch.Reconnected || len(batch.Events) != 0 {
		t.Fatalf("a heartbeat was due, and %+v was posted", batch)
	}
}

// A Worker of the release before the log, which deploys apart from HQ's,
// sends each event as it is and no opening, before the listener holds an id
// and after it does; each connection to it is heard, and HQ reads again.
func TestAHubWithNoLogIsHeardAndHQReadsAgain(t *testing.T) {
	bridge, batches := hq(t)
	drops := []chan struct{}{make(chan struct{}), make(chan struct{})}
	var dials atomic.Int32
	w := newHub(t, nil)
	w.serve = func(ctx context.Context, conn *websocket.Conn) {
		switch dials.Add(1) {
		case 1:
			sent(drops[0], []byte(pushEvent))(ctx, conn)
		case 2:
			opened(unresumed, drops[1], asLogged(7, pushEvent))(ctx, conn)
		default:
			sent(nil, []byte(pushEvent))(ctx, conn)
		}
	}
	listener := listenerFor(t, w, bridge)
	listener.Burst.Heartbeat = 10 * time.Millisecond
	run(t, listener)

	for i, drop := range drops {
		next(t, w.presented, "dial")
		if batch := events(t, batches); !batch.Reconnected {
			t.Fatalf("connection %d began with %+v, not a read", i+1, batch)
		}
		if batch := events(t, batches); len(batch.Events) != 1 {
			t.Fatalf("connection %d posted the event as %+v", i+1, batch)
		}
		heartbeat(t, batches)
		close(drop)
	}
	if presented := next(t, w.presented, "dial after the log"); presented != "7" {
		t.Fatalf("the reconnect presented %q, not the event HQ took", presented)
	}
	if batch := events(t, batches); !batch.Reconnected {
		t.Fatalf("a Hub with no log was not read again for: %+v", batch)
	}
	if batch := events(t, batches); len(batch.Events) != 1 {
		t.Fatalf("the event was posted as %+v", batch)
	}
}

// sent sends each message as a Hub with no log does, with no opening, then
// holds the connection until the listener leaves or drop closes.
func sent(drop <-chan struct{}, messages ...[]byte) func(context.Context, *websocket.Conn) {
	return func(ctx context.Context, conn *websocket.Conn) {
		for _, message := range messages {
			_ = conn.Write(ctx, websocket.MessageText, message)
		}
		select {
		case <-ctx.Done():
		case <-drop:
		}
	}
}

// dropped drops a connection as soon as the Hub has opened it.
func dropped() <-chan struct{} {
	closed := make(chan struct{})
	close(closed)
	return closed
}

// localHub is the Worker on this host as the listener meets it: newHub's
// handler, served on a socket in this account's directory with the mode
// severino-hq-workerd.socket gives it. systemd, not this account, owns that
// node on a host, which a test cannot make, so the node's owner is not read.
func localHub(t *testing.T, serve func(context.Context, *websocket.Conn)) (*hub, string) {
	t.Helper()
	w := newHub(t, serve)
	path := filepath.Join(socketDir(t), "events.sock")
	server := &http.Server{Handler: w.Config.Handler}
	served := listen(t, path)
	if err := os.Chmod(path, 0o666); err != nil {
		t.Fatal(err)
	}
	go func(l net.Listener) { _ = server.Serve(l) }(served)
	t.Cleanup(func() { server.Close() })
	return w, path
}

// answeredBy stands in the kernel's answer for who is at the other end of
// each connection to the socket at path.
func answeredBy(t *testing.T, path string, uid int) {
	t.Helper()
	previous := readPeerUID
	t.Cleanup(func() { readPeerUID = previous })
	readPeerUID = func(conn net.Conn) (int, error) {
		if conn.RemoteAddr().String() == path {
			return uid, nil
		}
		return previous(conn)
	}
}

func TestAnEventFromThisHostsWorkerIsPostedFromItsOwnChannel(t *testing.T) {
	bridge, batches := hq(t)
	w, path := localHub(t, opened(unresumed, nil, asLogged(1, pushEvent)))
	answeredBy(t, path, SocketActivator)
	listener, err := NewLocalListener(path, secret.New(socketToken), bridge.Events, slog.New(slog.DiscardHandler))
	if err != nil {
		t.Fatal(err)
	}
	run(t, listener)

	next(t, w.dialed, "connection to this host's Worker")
	if first := next(t, batches, "batch on connecting"); !first.Reconnected || first.Source != InboundSourceLocal {
		t.Fatalf("the first batch is %+v, not a reconnect of the local channel", first)
	}
	if batch := next(t, batches, "batch of the event"); batch.Source != InboundSourceLocal || len(batch.Events) != 1 {
		t.Fatalf("the event arrived as %+v", batch)
	}
}

// lines is a logger whose each line the test reads.
type lines chan string

func (l lines) Write(p []byte) (int, error) {
	l <- string(p)
	return len(p), nil
}

// A socket bound by an account rather than handed to the Worker by systemd
// is not the one systemd bound, so the token is never presented to it.
func TestThisHostsWorkerIsReachedOnlyOnTheSocketSystemdBound(t *testing.T) {
	bridge, _ := hq(t)
	w, path := localHub(t, holding)
	answeredBy(t, path, os.Geteuid())
	logged := make(lines, 64)
	listener, err := NewLocalListener(path, secret.New(socketToken), bridge.Events, slog.New(slog.NewTextHandler(logged, nil)))
	if err != nil {
		t.Fatal(err)
	}
	run(t, listener)

	if line := next(t, logged, "lost socket"); !strings.Contains(line, "answered by another account") {
		t.Fatalf("the listener said %q", line)
	}
	select {
	case <-w.dialed:
		t.Fatal("the listener reached a socket systemd did not bind")
	default:
	}
}
