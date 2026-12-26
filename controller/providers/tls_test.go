package providers

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// must is value, whose making no test expects to fail.
func must[T any](value T, err error) T {
	if err != nil {
		panic(err)
	}
	return value
}

// testRoot is the authority a test's own certificates are issued by.
var testRoot = sync.OnceValues(func() (*x509.Certificate, *ecdsa.PrivateKey) {
	key := must(ecdsa.GenerateKey(elliptic.P256(), rand.Reader))
	template := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "Test Root", Organization: []string{"Example CA"}}, NotBefore: time.Unix(0, 0), NotAfter: time.Date(2040, 1, 1, 0, 0, 0, 0, time.UTC), IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign}
	return must(x509.ParseCertificate(must(x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)))), key
})

// issuedUntil is a new certificate for names: its chain, leaf then root, and
// its PKCS #8 key.
func issuedUntil(notAfter time.Time, names ...string) (string, string) {
	root, rootKey := testRoot()
	key := must(ecdsa.GenerateKey(elliptic.P256(), rand.Reader))
	template := &x509.Certificate{SerialNumber: must(rand.Int(rand.Reader, big.NewInt(1<<62))), Subject: pkix.Name{CommonName: names[0]}, DNSNames: names, NotBefore: time.Unix(0, 0), NotAfter: notAfter}
	block := func(kind string, der []byte) string {
		return string(pem.EncodeToMemory(&pem.Block{Type: kind, Bytes: der}))
	}
	return block("CERTIFICATE", must(x509.CreateCertificate(rand.Reader, template, root, &key.PublicKey, rootKey))) + block("CERTIFICATE", root.Raw),
		block("PRIVATE KEY", must(x509.MarshalPKCS8PrivateKey(key)))
}

// certificates puts a certificate made for the run where a table names one:
// {{chain old}} is the one about to expire, {{key new}} the key of its successor,
// {{bundle other}} a pair another server holds.
var certificates = sync.OnceValue(func() *strings.Replacer {
	pairs := []string{}
	for name, days := range map[string]int{"old": 5, "other": 40, "new": 90} {
		chain, key := issuedUntil(estateNow.AddDate(0, 0, days), "app.example.com", "b.example.com")
		leaf, root, err := splitChain([]byte(chain))
		for part, text := range map[string]string{"chain": chain, "key": key, "leaf": string(must(leaf, err)), "ca": string(root), "bundle": string(edge.Bundle([]byte(chain), []byte(key)))} {
			pairs = append(pairs, "{{"+part+" "+name+"}}", strings.Trim(string(must(runtime.EncodePayload(text))), `"`))
		}
	}
	return strings.NewReplacer(pairs...)
})

// What is not a certificate for every name, with its own key, is never saved.
func TestIssuedCertificateIsCheckedBeforeItIsSaved(t *testing.T) {
	chain, key := issuedUntil(estateNow, "a.example.com", "*.a.example.com")
	_, other := issuedUntil(estateNow, "a.example.com")
	dir := filepath.Join(t.TempDir(), "certificate", "a")
	for _, test := range []struct {
		chain, key string
		names      []string
		want       string
	}{
		{chain, key, []string{"a.example.com", "b.example.com", "c.example.com"}, "issued certificate is missing names: b.example.com, c.example.com"},
		{chain, other, nil, "certificate and private key do not match"},
		{"not a certificate", key, nil, "certificate unreadable"},
		{chain, "not a key", nil, "private key unreadable"},
	} {
		if err := saveIssued(dir, issued{fullchain: []byte(test.chain), privateKey: []byte(test.key)}, test.names); err == nil || !strings.HasPrefix(err.Error(), test.want) {
			t.Errorf("%v, want %s", err, test.want)
		}
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("a lineage appeared: %v", err)
	}
	if err := saveIssued(dir, issued{fullchain: []byte(chain), privateKey: []byte(key)}, []string{"a.example.com", "*.a.example.com"}); err != nil {
		t.Error(err)
	}
}

// A certificate's facts, and its files where they moved, are written on the
// item it names, and not again while the item says them. A vault that refuses
// is noted on the report, which stands.
func TestACertificatesFactsAreRecordedOnce(t *testing.T) {
	const get, edit = "op item get cert --vault Example --format json", "op item edit cert --vault Example --tags hq-managed,mine Covers[text]=app.example.com, b.example.com Expires[date]=2030-06-15 Fingerprint (SHA-256)[text]=%s Installed on[text]=edge Issued by[text]=Example CA fullchain[file]=<staged>/fullchain privkey[file]=<staged>/privkey"
	certificate := certificates()
	served := json.RawMessage(certificate.Replace(`"{{chain new}}"`))
	var chain string
	if err := json.Unmarshal(served, &chain); err != nil {
		t.Fatal(err)
	}
	fingerprint := fmt.Sprintf("%x", sha256.Sum256(must(edge.FirstCertificate([]byte(chain))).Raw))
	e := newEstate(t, replies{
		"lineage a": json.RawMessage(certificate.Replace(`["{{chain new}}","{{key new}}"]`)), "TLS 192.0.2.9 app.example.com": served,
		get: json.RawMessage(`{"tags":["mine"],"fields":[{"label":"notes","type":"STRING","value":"kept"}]}`), fmt.Sprintf(edit, fingerprint): json.RawMessage(`{"$status":1}`),
	})
	reconcile := func() runtime.PublishedFact {
		t.Helper()
		result, err := e.controller().runAction(t.Context(), runtime.ResourceKindTLSCertificate, "reconcile", Object{
			"certificate_name": "a", "domains": []any{"app.example.com", "b.example.com"}, "consumers": []any{Object{"kind": "caddy", "name": "edge", "connection_ref": "edge", "verify_domains": []any{"app.example.com"}}},
			"publish_to": []any{Object{"name": "vault", "connection_ref": "vault", "item": "cert", "vault": "Example"}},
		}, nil)
		if err != nil || result.Changed {
			t.Fatalf("%+v, %v", result, err)
		}
		return result.Status.(*runtime.TLSCertificateStatus).PublishedFacts[0]
	}
	if fact := reconcile(); fact.Written || fact.Detail == "" {
		t.Errorf("refused: %+v", fact)
	}
	expires := time.Date(2030, 6, 15, 0, 0, 0, 0, time.Local).Unix()
	e.answers[fmt.Sprintf(edit, fingerprint)] = fmt.Appendf(nil, `{"$body":"","$then":{%q:{"tags":["mine","hq-managed"],"files":[{"name":"fullchain"},{"name":"privkey"}],"fields":[
		{"label":"Covers","type":"STRING","value":"app.example.com, b.example.com"},{"label":"Expires","type":"DATE","value":"%d"},{"label":"Fingerprint (SHA-256)","type":"STRING","value":%q},
		{"label":"Installed on","type":"STRING","value":"edge"},{"label":"Issued by","type":"STRING","value":"Example CA"}]}}}`, get, expires, fingerprint)
	if fact := reconcile(); !fact.Written || fact.Material != "written" {
		t.Errorf("recorded: %+v", fact)
	}
	if fact := reconcile(); fact.Written || fact.Material != "current" || len(e.wrote(0)) != 2 {
		t.Errorf("recorded already: %+v, %+v", fact, e.wrote(0))
	}
}

// A server that serves the certificate is left alone while another is given it.
func TestOnlyAServerNotServingTheCertificateIsInstalledOn(t *testing.T) {
	saved := certificates().Replace
	e := newEstate(t, replies{
		"lineage a": json.RawMessage(saved(`["{{chain new}}","{{key new}}"]`)), "TLS 192.0.2.9 app.example.com": json.RawMessage(saved(`"{{chain new}}"`)),
		"TLS 192.0.2.8 b.example.com": json.RawMessage(saved(`"{{chain old}}"`)), "ssh hq snapshot": json.RawMessage(`""`),
		"ssh hq deploy": json.RawMessage(saved(`{"$body":{"version":"5","reloaded":true},"$then":{"TLS 192.0.2.8 b.example.com":"{{chain new}}"}}`)),
	})
	ctx := runtime.WithVerification(t.Context(), &runtime.Verification{TimeoutSeconds: 30, IntervalSeconds: 5})
	_, err := e.controller().reconcileTLS(ctx, runtime.TLSCertificateSpec{CertificateName: "a", Domains: []string{"app.example.com", "b.example.com"}, Consumers: []runtime.TLSConsumer{
		{Kind: runtime.TLSConsumerKindCaddy, Name: "edge", ConnectionRef: "edge", VerifyDomains: []string{"app.example.com"}},
		{Kind: runtime.TLSConsumerKindCaddy, Name: "hq", ConnectionRef: "hq", VerifyDomains: []string{"b.example.com"}},
	}})
	if wrote := e.wrote(0); err != nil || len(wrote) != 1 || wrote[0].request != "ssh hq deploy" {
		t.Fatalf("%v, wrote %v", err, wrote)
	}
}

// A name added to a certificate is issued for: the saved one lacks it, so it is
// not installed again in its place.
func TestASavedCertificateThatLacksANameIsNotInstalledAgain(t *testing.T) {
	c := newEstate(t).controller()
	spec := runtime.TLSCertificateSpec{CertificateName: "a", Domains: []string{"app.example.com"}, RenewalWindowDays: 30}
	chain, key := issuedUntil(estateNow.AddDate(0, 0, 90), spec.Domains...)
	if err := saveLineage(must(c.lineagePath(spec)), []byte(chain), []byte(key)); err != nil {
		t.Fatal(err)
	}
	for _, names := range [][]string{{"app.example.com"}, {"app.example.com", "b.example.com"}} {
		spec.Domains = names
		if pair, err := c.resumableLineage(spec, []placement{{}}); err != nil || (pair != nil) != (len(names) == 1) {
			t.Errorf("%v: %v, %v", names, pair, err)
		}
	}
}

// A TLS read that fails says why in words, by the first stage that failed.
func TestTLSFailuresSayTheStageThatFailed(t *testing.T) {
	for _, c := range []struct {
		classify func(error) *tlsReadError
		cause    error
		want     string
	}{
		{dialFailure, errors.Join(&net.DNSError{Err: "missing", Name: "example.com"}, context.DeadlineExceeded), "name does not resolve"},
		{dialFailure, errors.Join(syscall.ECONNREFUSED, syscall.ECONNRESET), "connection refused"},
		{dialFailure, errors.Join(syscall.ECONNRESET, context.DeadlineExceeded), "connection reset"},
		{dialFailure, context.DeadlineExceeded, "timed out"},
		{dialFailure, errors.New("other"), "connection failed"},
		{handshakeFailure, errors.Join(x509.UnknownAuthorityError{}, syscall.ECONNRESET), "certificate not trusted for this name"},
		{handshakeFailure, errors.Join(io.EOF, context.DeadlineExceeded), "connection closed during handshake"},
		{handshakeFailure, errors.Join(syscall.ECONNRESET, context.DeadlineExceeded), "connection reset"},
		{handshakeFailure, context.DeadlineExceeded, "timed out"},
		{handshakeFailure, errors.New("unknown"), "handshake failed"},
	} {
		if got := c.classify(c.cause); got.Error() != c.want || !errors.Is(got, c.cause) {
			t.Errorf("%v is %q, want %q", c.cause, got, c.want)
		}
	}
}

// The TLS observer verifies chain and name against the configured roots: a
// certificate the controller does not trust is refused, one it does is read.
func TestTLSObserverVerifiesTheServedCertificate(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer server.Close()
	address := server.Listener.Addr().String()
	ca := filepath.Join(t.TempDir(), "ca.pem")
	_ = os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0o600)
	for _, test := range []struct {
		ca, name string
		trusted  bool
	}{{"", "example.com", false}, {ca, "other.example", false}, {ca, "example.com", true}} {
		der, err := NetTLSDialer{Roots: must(runtime.Roots(test.ca))}.peerAt(t.Context(), test.name, address)
		if test.trusted != (err == nil && len(der) > 0) || err != nil && err.Error() != "certificate not trusted for this name" {
			t.Errorf("%s by %q: %v", test.name, test.ca, err)
		}
	}
}

// acmeConnection is the ACME account certificates are ordered with.
func acmeConnection(ref, email, directoryURL string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: "acme", ACME: &connections.ACME{Email: email, DirectoryURL: directoryURL}}
}
