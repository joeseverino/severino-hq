package providers

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/go-acme/lego/v5/challenge/dns01"
	"github.com/letsencrypt/pebble/v2/ca"
	"github.com/letsencrypt/pebble/v2/db"
	"github.com/letsencrypt/pebble/v2/va"
	"github.com/letsencrypt/pebble/v2/wfe"
	"github.com/miekg/dns"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// authority is Pebble, Let's Encrypt's ACME test server, run in process, with
// the resolver both it and lego ask for the challenge records placed on the
// estate. Its goroutines outlive any one test, so it starts once, outside
// every synctest bubble, from TestMain.
var authority struct {
	directory string
	store     *db.MemoryStore
	roots     *x509.CertPool
	mu        sync.Mutex
	records   map[string][]string // by name
}

// startAuthority starts the resolver and the authority; the function it
// returns stops them.
func startAuthority() (func(), error) {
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
	resolver := &dns.Server{Listener: listener, Handler: dns.HandlerFunc(answerChallenge)}
	go func() { _ = resolver.ActivateAndServe() }()
	address := listener.Addr().String()
	dns01.SetDefaultClient(dns01.NewClient(&dns01.Options{RecursiveNameservers: []string{address}, TCPOnly: true}))

	quiet := log.New(io.Discard, "", 0)
	authority.store, authority.records, authority.roots = db.NewMemoryStore(), map[string][]string{}, x509.NewCertPool()
	issuer := ca.New(quiet, authority.store, "", "ecdsa", 0, 1, map[string]ca.Profile{"default": {}})
	frontEnd := wfe.New(quiet, authority.store, va.New(quiet, 0, 0, false, address, authority.store), issuer, nil, false, false, 0, 0)
	server := httptest.NewTLSServer(frontEnd.Handler())
	authority.roots.AddCert(server.Certificate())
	authority.directory = server.URL + wfe.DirectoryPath
	return func() {
		server.Close()
		_ = resolver.Shutdown()
	}, nil
}

func answerChallenge(w dns.ResponseWriter, query *dns.Msg) {
	answer := new(dns.Msg)
	answer.SetReply(query)
	question := query.Question[0]
	if question.Qtype == dns.TypeTXT {
		authority.mu.Lock()
		for _, value := range authority.records[strings.TrimSuffix(question.Name, ".")] {
			answer.Answer = append(answer.Answer, &dns.TXT{Hdr: dns.RR_Header{Name: question.Name, Rrtype: dns.TypeTXT, Class: dns.ClassINET, Ttl: 60}, Txt: []string{value}})
		}
		authority.mu.Unlock()
	}
	_ = w.WriteMsg(answer)
}

const challengeRecords = "cloudflare.example.com/zones/inner/dns_records"

// issuance is an order for a name and its wildcard, two authorizations proved
// by one record name, on an estate whose zone holds what the authority reads.
type issuance struct {
	*estate
	c    *Controller
	spec runtime.TLSCertificateSpec
}

// newIssuance orders for a name of the test's own under zone.
func newIssuance(t *testing.T, name string) *issuance {
	t.Helper()
	f := &issuance{estate: newEstate(t, replies{
		// The nearest zone holds the record: the outer one has no answer.
		"GET cloudflare.example.com/zones":       json.RawMessage(`{"success":true,"result":[{"id":"outer","name":"example.com"},{"id":"inner","name":"` + name + `"}]}`),
		"POST " + challengeRecords:               json.RawMessage(`{"success":true,"result":{"id":"placed","type":"TXT"}}`),
		"DELETE " + challengeRecords + "/placed": json.RawMessage(`{"success":true,"result":{"id":"placed"}}`),
	}), spec: runtime.TLSCertificateSpec{CertificateName: "a", Domains: []string{name, "*." + name}}}
	f.held = runtime.NewConnections(append(f.held.All(), acmeConnection("acme", "ops@example.com", authority.directory))...)
	if err := os.Mkdir(f.env.ACMEDir, 0o700); err != nil {
		t.Fatal(err)
	}
	record := "_acme-challenge." + name
	f.refuse = func(ask asked) bool {
		authority.mu.Lock()
		defer authority.mu.Unlock()
		var placed struct{ Content string }
		switch method, _, _ := strings.Cut(ask.request, " "); {
		case !strings.Contains(ask.request, challengeRecords):
		case method == http.MethodPost && json.Unmarshal([]byte(ask.sent), &placed) == nil:
			authority.records[record] = append(authority.records[record], strings.Trim(placed.Content, `"`))
		case method == http.MethodDelete:
			delete(authority.records, record)
		}
		return false
	}
	f.c = f.controller()
	// Its connections close after each answer, so none outlives the bubble.
	f.c.ACMEHTTP = &http.Client{Transport: &http.Transport{DisableKeepAlives: true, TLSClientConfig: &tls.Config{RootCAs: authority.roots}}}
	return f
}

func (f *issuance) order(t *testing.T) error {
	_, _, err := f.c.issueCertificate(t.Context(), f.spec)
	return err
}

// saved is the files of the lineage and any a save left beside it.
func (f *issuance) saved(t *testing.T) map[string]string {
	t.Helper()
	dir := must(f.c.lineagePath(f.spec))
	files := map[string]string{}
	for _, path := range append(must(filepath.Glob(filepath.Join(dir, "*"))), must(filepath.Glob(filepath.Join(filepath.Dir(dir), ".*")))...) {
		info := must(os.Stat(path))
		files[info.Name()+" "+info.Mode().String()] = string(must(os.ReadFile(path)))
	}
	return files
}

// challenges is how many records were asked for and how many were removed.
func (f *issuance) challenges() (placed, removed int) {
	for _, write := range f.wrote(0) {
		switch {
		case strings.HasPrefix(write.request, "POST "+challengeRecords):
			placed++
		case strings.HasPrefix(write.request, "DELETE "+challengeRecords):
			removed++
		}
	}
	return placed, removed
}

// peers answers a TLS read with the leaf of the chain it returns.
type peers func() string

func (p peers) Peer(context.Context, string, string) ([]byte, error) {
	leaf, err := edge.FirstCertificate([]byte(p()))
	return leaf.Raw, err
}

// A renewal whose saved certificate is the one already served orders a new
// one, saves it, installs it and leaves no challenge record and no credential.
func TestARenewalOrdersACertificateAndRemovesItsChallenges(t *testing.T) {
	f := newIssuance(t, "renewed.example.com")
	oldChain, oldKey := issuedUntil(estateNow.AddDate(0, 0, 5), f.spec.Domains...)
	if err := saveLineage(must(f.c.lineagePath(f.spec)), []byte(oldChain), []byte(oldKey)); err != nil {
		t.Fatal(err)
	}
	f.answers["ssh edge snapshot"], f.answers["ssh edge deploy"] = edge.Bundle([]byte(oldChain), []byte(oldKey)), []byte(`""`)
	chain := func() string { return f.saved(t)["fullchain.pem -rw-r--r--"] }
	f.c.TLS = peers(chain)
	f.spec.Consumers = []runtime.TLSConsumer{{Kind: "caddy", Name: "edge", ConnectionRef: "edge", VerifyDomains: f.spec.Domains[:1]}}
	synctest.Test(t, func(t *testing.T) {
		ctx := runtime.WithVerification(t.Context(), &runtime.Verification{TimeoutSeconds: 30, IntervalSeconds: 5})
		result, err := f.c.renewTLS(ctx, f.spec, nil)
		if err != nil || result.Status.(*runtime.TLSCertificateStatus).ArtifactSource != "new_issuance" {
			t.Fatalf("%+v, %v", result, err)
		}
	})
	files := f.saved(t)
	key := files["privkey.pem -rw-------"]
	if _, err := validateCertificate([]byte(chain()), []byte(key), f.spec.Domains); err != nil || len(files) != 2 || strings.Count(chain(), "BEGIN CERTIFICATE") < 2 || chain() == oldChain {
		t.Fatalf("saved %v: %v", files, err)
	}
	if deployed := f.wrote(0); deployed[len(deployed)-1].sent != string(edge.Bundle([]byte(chain()), []byte(key))) {
		t.Error("what was installed is not what was saved")
	}
	if placed, removed := f.challenges(); placed != 2 || removed != 2 {
		t.Fatalf("placed %d challenge records, removed %d", placed, removed)
	}
	_ = filepath.WalkDir(f.env.ACMEDir, func(path string, _ os.DirEntry, _ error) error {
		if data, err := os.ReadFile(path); err == nil && bytes.Contains(data, []byte("synthetic")) {
			t.Fatalf("%s holds the Cloudflare token", path)
		}
		return nil
	})
}

// The records get the configured wait once, however many names the order
// proves, and the longest wait the setting accepts still ends in a
// certificate; the authority's own polling adds seconds, never a second wait.
func TestIssuanceWaitsOnceForPropagation(t *testing.T) {
	f := newIssuance(t, "waited.example.com")
	f.c.Env.ACMEPropagationSeconds = "3600"
	synctest.Test(t, func(t *testing.T) {
		start := time.Now()
		if err := f.order(t); err != nil {
			t.Fatal(err)
		}
		if waited := time.Since(start); waited < time.Hour || waited >= 2*time.Hour {
			t.Fatalf("propagation wait: %v", waited)
		}
		ctx, cancel := context.WithCancel(t.Context())
		cancel()
		if _, err := f.c.challenges(time.Minute).wait(ctx, "", "", "", nil); err == nil {
			t.Fatal("a cancelled order still waited")
		}
	})
}

// The account is registered with the key saved, which signs in the next order.
func TestIssuanceRegistersANewAccountOnce(t *testing.T) {
	f := newIssuance(t, "account.example.com")
	synctest.Test(t, func(t *testing.T) {
		for range 2 {
			if err := f.order(t); err != nil {
				t.Fatal(err)
			}
		}
	})
	path := accountKeyPath(f.env.ACMEDir, authority.directory)
	if info := must(os.Stat(path)); info.Mode().Perm() != 0o600 {
		t.Fatalf("the account key is %v", info.Mode())
	}
	key := must(edge.FirstPrivateKey(must(os.ReadFile(path))))
	account := must(authority.store.GetAccountByKey(key.Public()))
	if !slices.Equal(account.Contact, []string{"mailto:ops@example.com"}) || len(authority.store.GetOrdersByAccountID(account.ID)) != 2 {
		t.Fatalf("%+v", account)
	}
}

// A failure at any step leaves the lineage that was there, or none, and no
// challenge record behind.
func TestFailedIssuanceLeavesNoPartialLineage(t *testing.T) {
	for name, c := range map[string]struct {
		prepare func(f *issuance)
		want    string
		placed  int
		removed int
	}{
		"order-refused": {func(f *issuance) {
			if err := authority.store.AddBlockedDomain(f.spec.Domains[0]); err != nil {
				t.Fatal(err)
			}
		}, "did not issue the certificate", 0, 0},
		"record-refused": {func(f *issuance) {
			f.answers["POST "+challengeRecords] = []byte(`{"$status":200,"$body":{"success":true,"result":{"id":"placed","type":"TXT"}},"$then":{"POST ` + challengeRecords + `":{"$status":403}}}`)
		}, "cloudflare refused the request", 2, 1},
		"not-answered": {func(f *issuance) { f.refuse = func(asked) bool { return false } }, "did not issue the certificate", 2, 2},
	} {
		for _, existing := range []bool{false, true} {
			t.Run(name, func(t *testing.T) {
				f := newIssuance(t, name+".example.com")
				if existing {
					if err := saveLineage(must(f.c.lineagePath(f.spec)), []byte("chain"), []byte("key")); err != nil {
						t.Fatal(err)
					}
				}
				before := f.saved(t)
				c.prepare(f)
				synctest.Test(t, func(t *testing.T) {
					if err := f.order(t); err == nil || !strings.Contains(err.Error(), c.want) {
						t.Fatalf("error: %v", err)
					}
				})
				if placed, removed := f.challenges(); placed != c.placed || removed != c.removed {
					t.Errorf("placed %d challenge records, removed %d", placed, removed)
				}
				if after := f.saved(t); !maps.Equal(before, after) {
					t.Errorf("the lineage was %v, and is %v", before, after)
				}
			})
		}
	}
}

// When the certificate was issued but a record could not be removed, the
// certificate is kept and the failure is still reported: the next renewal
// resumes from the saved lineage.
func TestIssuanceKeepsTheCertificateWhenCleanupFails(t *testing.T) {
	f := newIssuance(t, "kept.example.com")
	f.answers["DELETE "+challengeRecords+"/placed"] = []byte(`{"$status":403}`)
	synctest.Test(t, func(t *testing.T) {
		if err := f.order(t); err == nil || !strings.Contains(err.Error(), "the challenge record _acme-challenge.kept.example.com could not be removed") {
			t.Fatalf("error: %v", err)
		}
	})
	if files := f.saved(t); len(files) != 2 {
		t.Fatalf("saved %v", files)
	}
}

// A setting, a name or a state the controller cannot use stops issuance
// before the authority or Cloudflare is asked.
func TestIssuanceRefusesWhatItCannotUse(t *testing.T) {
	type refusal struct {
		want    string
		prepare func(f *issuance)
	}
	refused := []refusal{}
	for _, value := range []string{"soon", "-1", "3601"} {
		refused = append(refused, refusal{"ACME_PROPAGATION_SECONDS", func(f *issuance) { f.c.Env.ACMEPropagationSeconds = value }})
	}
	for _, name := range []string{"--server=x", "a.example.com\n"} {
		refused = append(refused, refusal{"a certificate domain is not a domain name", func(f *issuance) { f.spec.Domains = append(f.spec.Domains, name) }})
	}
	if os.Getuid() != 0 { // root writes anywhere
		refused = append(refused, refusal{"ACME state directory is not writable", func(f *issuance) {
			_ = os.Chmod(f.env.ACMEDir, 0o500)
			f.t.Cleanup(func() { _ = os.Chmod(f.env.ACMEDir, 0o700) })
		}})
	}
	for _, c := range refused {
		f := newIssuance(t, "unused.example.com")
		c.prepare(f)
		if err := f.order(t); err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%v, want %s", err, c.want)
		}
		if _, err := os.Stat(accountKeyPath(f.env.ACMEDir, authority.directory)); err == nil || len(f.requests()) != 0 {
			t.Errorf("%s: something was asked first", c.want)
		}
	}
}
