package providers

import (
	"context"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"sync"
	"testing"

	"github.com/go-acme/lego/v5/challenge/dns01"
	"github.com/letsencrypt/pebble/v2/ca"
	"github.com/letsencrypt/pebble/v2/db"
	"github.com/letsencrypt/pebble/v2/va"
	"github.com/letsencrypt/pebble/v2/wfe"
	"github.com/miekg/dns"
)

// testAuthority is Pebble, Let's Encrypt's ACME test server, run in process.
// Its goroutines outlive any one test, so it starts once, outside every
// synctest bubble, from TestMain.
type testAuthority struct {
	directory string
	store     *db.MemoryStore
}

var (
	// validating checks each DNS-01 answer against challengeDNS.
	validating *testAuthority
	// accepting takes every answer, for harnesses whose records are canned.
	accepting *testAuthority
	// challengeDNS is the resolver both Pebble and lego ask, answering TXT
	// from the records dnsFakes hold.
	challengeDNS = &txtRecords{values: map[string][]string{}}
	// authorityRoots is what the authorities' addresses are trusted through.
	authorityRoots = x509.NewCertPool()
)

// startAuthorities starts the resolver and both authorities; the function
// it returns stops them.
func startAuthorities() (func(), error) {
	// Pebble reads its knobs from the environment: no refused nonces, no
	// reused authorizations, no random pauses, so a run is deterministic.
	for name, value := range map[string]string{"PEBBLE_WFE_NONCEREJECT": "0", "PEBBLE_AUTHZREUSE": "0", "PEBBLE_VA_NOSLEEP": "1"} {
		if err := os.Setenv(name, value); err != nil {
			return nil, err
		}
	}
	listener, err := (&net.ListenConfig{}).Listen(context.Background(), "tcp", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	resolver := &dns.Server{Listener: listener, Handler: challengeDNS}
	go func() { _ = resolver.ActivateAndServe() }()
	address := listener.Addr().String()
	dns01.SetDefaultClient(dns01.NewClient(&dns01.Options{RecursiveNameservers: []string{address}, TCPOnly: true}))

	quiet := log.New(io.Discard, "", 0)
	start := func(alwaysValid bool) (*testAuthority, *httptest.Server, error) {
		if err := os.Setenv("PEBBLE_VA_ALWAYS_VALID", strconv.FormatBool(alwaysValid)); err != nil {
			return nil, nil, err
		}
		store := db.NewMemoryStore()
		authority := ca.New(quiet, store, "", "ecdsa", 0, 1, map[string]ca.Profile{"default": {}})
		frontEnd := wfe.New(quiet, store, va.New(quiet, 0, 0, false, address, store), authority, nil, false, false, 0, 0)
		server := httptest.NewTLSServer(frontEnd.Handler())
		authorityRoots.AddCert(server.Certificate())
		return &testAuthority{directory: server.URL + wfe.DirectoryPath, store: store}, server, nil
	}
	var first, second *httptest.Server
	if validating, first, err = start(false); err != nil {
		return nil, err
	}
	if accepting, second, err = start(true); err != nil {
		return nil, err
	}
	return func() {
		first.Close()
		second.Close()
		_ = resolver.Shutdown()
	}, nil
}

// txtRecords is the TXT records every dnsFake holds, by name.
type txtRecords struct {
	mu     sync.Mutex
	values map[string][]string
}

func (t *txtRecords) ServeDNS(w dns.ResponseWriter, query *dns.Msg) {
	answer := new(dns.Msg)
	answer.SetReply(query)
	question := query.Question[0]
	if question.Qtype == dns.TypeTXT {
		t.mu.Lock()
		for _, value := range t.values[strings.TrimSuffix(question.Name, ".")] {
			answer.Answer = append(answer.Answer, &dns.TXT{Hdr: dns.RR_Header{Name: question.Name, Rrtype: dns.TypeTXT, Class: dns.ClassINET, Ttl: 60}, Txt: []string{value}})
		}
		t.mu.Unlock()
	}
	_ = w.WriteMsg(answer)
}

func (t *txtRecords) add(name, value string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.values[name] = append(t.values[name], value)
}

func (t *txtRecords) remove(name, value string) {
	t.mu.Lock()
	defer t.mu.Unlock()
	for i, held := range t.values[name] {
		if held == value {
			t.values[name] = append(t.values[name][:i], t.values[name][i+1:]...)
			return
		}
	}
}

// inMemory serves handler on the in-memory network httptest gives a test, whose
// connections block durably, so a synctest bubble's clock moves past every
// wait. The function it returns points any transport the controller builds at
// the server, keeping that transport's own settings.
func inMemory(t *testing.T, handler http.Handler) (string, func(*http.Transport)) {
	t.Helper()
	server := httptest.NewTestServer(t, handler)
	dial := server.Client().Transport.(*http.Transport).DialContext
	return server.URL, func(transport *http.Transport) { transport.DialContext = dial }
}

// dnsFake is Cloudflare's DNS record surface, with state: records created
// are held until deleted, and answer challengeDNS's queries meanwhile.
type dnsFake struct {
	mu      sync.Mutex
	next    int
	records map[string][2]string // id -> name, content
	created []string
	deleted []string
	// refuseCreate refuses record creation after this many succeed; -1 never.
	refuseCreate int
	refuseDelete bool
	// unanswered keeps the records out of challengeDNS.
	unanswered bool
}

func newDNSFake(t *testing.T) (*dnsFake, string, func(*http.Transport)) {
	t.Helper()
	fake := &dnsFake{records: map[string][2]string{}, refuseCreate: -1}
	address, reach := inMemory(t, fake)
	t.Cleanup(func() {
		for _, record := range fake.records {
			challengeDNS.remove(record[0], strings.Trim(record[1], `"`))
		}
	})
	return fake, address, reach
}

func (f *dnsFake) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	ok := func(result any) {
		writeJSON(w, http.StatusOK, map[string]any{"success": true, "errors": []any{}, "result": result})
	}
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/zones":
		ok([]map[string]any{{"id": "zone-outer", "name": "example"}, {"id": "zone-a", "name": "a.example"}})
	case r.Method == http.MethodPost && r.URL.Path == "/zones/zone-a/dns_records":
		if f.refuseCreate >= 0 && len(f.created) >= f.refuseCreate {
			writeJSON(w, http.StatusBadRequest, map[string]any{"success": false, "errors": []map[string]any{{"code": 81058, "message": "record refused"}}})
			return
		}
		var body struct{ Type, Name, Content string }
		_ = json.NewDecoder(r.Body).Decode(&body)
		f.next++
		id := fmt.Sprintf("record%d", f.next)
		f.records[id] = [2]string{body.Name, body.Content}
		f.created = append(f.created, id)
		if !f.unanswered {
			challengeDNS.add(body.Name, strings.Trim(body.Content, `"`))
		}
		ok(map[string]any{"id": id, "type": body.Type, "name": body.Name, "content": body.Content, "ttl": 60})
	case r.Method == http.MethodDelete && strings.HasPrefix(r.URL.Path, "/zones/zone-a/dns_records/"):
		if f.refuseDelete {
			writeJSON(w, http.StatusBadRequest, map[string]any{"success": false, "errors": []map[string]any{{"code": 81044, "message": "record busy"}}})
			return
		}
		id := strings.TrimPrefix(r.URL.Path, "/zones/zone-a/dns_records/")
		record := f.records[id]
		challengeDNS.remove(record[0], strings.Trim(record[1], `"`))
		delete(f.records, id)
		f.deleted = append(f.deleted, id)
		ok(map[string]any{"id": id})
	default:
		writeJSON(w, http.StatusNotFound, map[string]any{"success": false, "errors": []map[string]any{{"code": 7003, "message": "no route"}}})
	}
}

func (f *dnsFake) remaining() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.records)
}
