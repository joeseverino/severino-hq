package main

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A release stops the listener and starts another, and an event the Worker
// logs between the two is a fact of its own that no read repairs, a sign-out
// among them: the one that starts anew hears it, and HQ reads nothing again.
func TestAListenerThatStartsAnewHearsTheEventLoggedWhileNoneRan(t *testing.T) {
	dir, err := os.MkdirTemp("", "hql")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })

	// HQ, which keeps the id each batch names beside the events it holds.
	var held atomic.Int64
	batches := make(chan runtime.InboundBatch, 64)
	socket := filepath.Join(dir, "bridge.sock")
	bridge, err := new(net.ListenConfig).Listen(t.Context(), "unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(socket, 0o600); err != nil {
		t.Fatal(err)
	}
	hq := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/last-event" {
			fmt.Fprintf(w, `{"ok":true,"last_event_id":%d}`, held.Load())
			return
		}
		var batch struct {
			runtime.InboundBatch
			LastEventID int64 `json:"last_event_id"`
		}
		data, _ := io.ReadAll(r.Body)
		if err := json.Unmarshal(data, &batch); err != nil {
			t.Errorf("HQ was sent %s: %v", data, err)
		}
		held.Store(batch.LastEventID)
		batches <- batch.InboundBatch
		_, _ = w.Write([]byte(`{"ok":true}`))
	})}
	go func() { _ = hq.Serve(bridge) }()
	t.Cleanup(func() { hq.Close() })

	// The Worker's Hub, which logs events 1 to newest and sends a listener what
	// follows the id it presents (worker/src/hub.ts since).
	var newest atomic.Int64
	newest.Store(1)
	hub := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		presented, _ := strconv.ParseInt(r.Header.Get("Last-Event-ID"), 10, 64)
		conn, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		ctx, last := conn.CloseRead(r.Context()), newest.Load()
		say := func(format string, args ...any) {
			_ = conn.Write(ctx, websocket.MessageText, fmt.Appendf(nil, format, args...))
		}
		say(`{"last_event_id":%d,"resumed":%t}`, last, presented > 0)
		for id := presented + 1; presented > 0 && id <= last; id++ {
			say(`{"id":%d,"arrival":{"provider":"pocket_id","event":"backchannel_logout","delivery_id":"example-%d","received_at":"2026-01-15T12:00:00Z"}}`, id, id)
		}
		<-ctx.Done()
	}))
	t.Cleanup(hub.Close)

	roots, document := filepath.Join(dir, "roots.pem"), filepath.Join(dir, "connections.json")
	for path, data := range map[string][]byte{
		roots: pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: hub.Certificate().Raw}),
		document: fmt.Appendf(nil, `{"schema_version":2,"connections":[{"ref":"events","provider":"cloudflare_events","manages":false,"store":{"vault":"v","item":"i"},"api_token":{"url":"wss%s/socket","api_token":"example-socket-token"}}]}`,
			strings.TrimPrefix(hub.URL, "https")),
	} {
		if err := os.WriteFile(path, data, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("HQ_CONTROLLER_CONNECTIONS", document)
	t.Setenv("HQ_CONTROLLER_CA_FILE", roots)
	t.Setenv("HQ_CONTROLLER_ID", "example")
	t.Setenv(EventsBridgeSocket, socket)

	// next is the first batch a listener started now posts.
	next := func() runtime.InboundBatch {
		t.Helper()
		ctx, stop := context.WithCancel(t.Context())
		ended := make(chan struct{})
		go func() { defer close(ended); listen(ctx, io.Discard) }()
		defer func() { stop(); <-ended }()
		select {
		case batch := <-batches:
			return batch
		case <-time.After(10 * time.Second):
			t.Fatal("the listener told HQ nothing")
			panic("unreachable")
		}
	}

	if first := next(); !first.Reconnected {
		t.Fatalf("a listener HQ took nothing from began with %+v, not a read", first)
	}
	newest.Store(2)
	if batch := next(); batch.Reconnected || len(batch.Events) != 1 || batch.Events[0].DeliveryID != "example-2" {
		t.Fatalf("a listener that started anew told HQ %+v, not the event it missed", batch)
	}
}
