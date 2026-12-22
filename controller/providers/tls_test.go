package providers

import (
	"context"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

var tlsNow = time.Date(2026, 1, 2, 12, 0, 0, 0, time.UTC)

type tlsHarness struct {
	r       *Registry
	http    *fakeHTTP
	dialer  *fakeDialer
	command *fakeCommander
}

func newTLSHarness(t *testing.T, env runtime.Environment, held ...connections.Connection) *tlsHarness {
	t.Helper()
	h := &fakeHTTP{routes: map[string]any{"/api/tokens": Object{"token": "synthetic"}}, fail: map[string]error{}, answers: map[string]any{}, writeFail: map[string]error{}}
	r := New(env, supplied(held...), h)
	harness := &tlsHarness{r: r, http: h}
	harness.dialer = &fakeDialer{http: h, certs: map[string][]byte{}}
	harness.command = &fakeCommander{http: h, outcomes: map[string]fakeOutcome{}}
	r.TLS, r.Commands = harness.dialer, &Commands{Env: r.Env, Supplied: r.Supplied, Exec: harness.command.exec, Remote: harness.command.remote}
	r.Now = func() time.Time { return tlsNow }
	return harness
}

func tlsEnv(t *testing.T) runtime.Environment {
	dir := t.TempDir()
	return runtime.Environment{SSHDir: filepath.Join(dir, "ssh"), ACMEDir: filepath.Join(dir, "acme")}
}

// tlsConsumers is the connections certificates are served through.
func tlsConsumers() []connections.Connection {
	return []connections.Connection{
		loginConnection(runtime.ConnectionProviderNPM, "npm", "https://example.invalid", "user", "synthetic"),
		sshConnection("caddy", connections.SSHTransport{Host: "edge.example", User: "deploy", Port: "22", HostKey: "ssh-ed25519 AAAA"}),
	}
}

// tlsIssuing is tlsConsumers with what an order needs: the Cloudflare token the
// challenge is answered with, and the certificate authority account.
func tlsIssuing(directory string) []connections.Connection {
	return append(tlsConsumers(),
		apiTokenConnection(runtime.ConnectionProviderCloudflareAPI, "cloudflare", "https://example.invalid", "synthetic"),
		acmeConnection("acme", "ops@example.test", directory),
	)
}

// issuingHarness is a harness whose renewals order from the accepting authority: the
// zone and challenge record calls answer on its Cloudflare routes, and the
// dialer serves the leaf last saved as "issued".
func issuingHarness(t *testing.T, env runtime.Environment) *tlsHarness {
	t.Helper()
	h := newTLSHarness(t, env, tlsIssuing(accepting.directory)...)
	h.r.ACMEHTTP = acmeClientFor()
	envelope := func(result any) Object { return Object{"success": true, "errors": []any{}, "result": result} }
	zones := []any{}
	for _, zone := range []string{"a", "b"} {
		zones = append(zones, Object{"id": "zone-" + zone, "name": zone + ".example"})
		h.http.answers["/zones/zone-"+zone+"/dns_records"] = envelope(Object{"id": "record", "type": "TXT"})
		h.http.answers["/zones/zone-"+zone+"/dns_records/record"] = envelope(Object{"id": "record"})
	}
	h.http.routes["/zones?page=1&per_page=50"] = envelope(zones)
	h.dialer.issued = func() []byte {
		lineage, _ := h.r.lineagePath(runtime.TLSCertificateSpec{CertificateName: "a"})
		chain, _, _ := readLineage(lineage)
		leaf, _ := pem.Decode(chain)
		return leaf.Bytes
	}
	_ = os.MkdirAll(env.ACMEDir, 0o700)
	return h
}

func verified(ctx context.Context) context.Context {
	return runtime.WithVerification(ctx, &runtime.Verification{TimeoutSeconds: 30, IntervalSeconds: 5})
}

func TestValidateCertificate(t *testing.T) {
	pki := newTestPKI(t)
	chain, key, der := pki.leaf(2, tlsNow.AddDate(0, 3, 0), "a.example", "*.a.example")
	digest := sha256.Sum256(der)
	got, err := validateCertificate(chain, key, []string{"a.example", "*.a.example"})
	if err != nil || got != strings.ToLower(base16(digest[:])) {
		t.Fatalf("fingerprint %q, %v", got, err)
	}
	if _, err := validateCertificate(chain, key, []string{"a.example", "b.example", "c.example"}); err == nil || err.Error() != "issued certificate is missing names: b.example, c.example" {
		t.Fatalf("missing names: %v", err)
	}
	_, other, _ := pki.leaf(3, tlsNow.AddDate(0, 3, 0), "a.example")
	if _, err := validateCertificate(chain, other, []string{"a.example"}); err == nil || err.Error() != "certificate and private key do not match" {
		t.Fatalf("mismatch: %v", err)
	}
	if _, err := validateCertificate([]byte("not a certificate"), key, nil); err == nil || !strings.HasPrefix(err.Error(), "certificate unreadable") {
		t.Fatalf("bad certificate: %v", err)
	}
	if _, err := validateCertificate(chain, []byte("not a key"), nil); err == nil || !strings.HasPrefix(err.Error(), "private key unreadable") {
		t.Fatalf("bad key: %v", err)
	}
}

func base16(data []byte) string {
	const digits = "0123456789abcdef"
	out := make([]byte, 0, len(data)*2)
	for _, b := range data {
		out = append(out, digits[b>>4], digits[b&15])
	}
	return string(out)
}

func TestBundleRoundTrip(t *testing.T) {
	fullchain, key, err := readBundle(edge.Bundle([]byte("chain"), []byte("key")))
	if err != nil || string(fullchain) != "chain" || string(key) != "key" {
		t.Fatalf("round trip: %q %q %v", fullchain, key, err)
	}
	for payload, want := range map[string]string{
		"":          "certificate snapshot was invalid",
		"not a tar": "certificate snapshot was invalid",
	} {
		if _, _, err := readBundle([]byte(payload)); err == nil || err.Error() != want {
			t.Fatalf("%q: %v", payload, err)
		}
	}
}

func TestDaysUntilAndCovers(t *testing.T) {
	for _, tc := range []struct {
		when time.Time
		want int
	}{{tlsNow.Add(90 * 24 * time.Hour), 90}, {tlsNow.Add(time.Second), 1}, {tlsNow, 0}, {tlsNow.Add(-time.Hour), -1}} {
		if got := daysUntil(tc.when, tlsNow); got != tc.want {
			t.Fatalf("daysUntil(%v) = %d, want %d", tc.when, got, tc.want)
		}
	}
	names := nameSet([]string{"*.example.test", "example.test"})
	if !certificateCovers("A.Example.Test.", names) || !certificateCovers("example.test", names) || certificateCovers("a.b.example.test", names) {
		t.Fatal("wildcard covers one label")
	}
}

func TestReconcileTLSReadsEveryConsumer(t *testing.T) {
	h := newTLSHarness(t, tlsEnv(t), tlsConsumers()...)
	pki := newTestPKI(t)
	_, _, current := pki.leaf(2, tlsNow.AddDate(0, 3, 0), "a.example")
	_, _, stale := pki.leaf(3, tlsNow.AddDate(0, 0, 10), "a.example")
	h.dialer.certs = map[string][]byte{"current": current, "stale": stale}
	h.dialer.phases = []map[string]fakeServe{{
		"edge.example|a.example":    {Cert: "current"},
		"edge.example|b.example":    {Error: "connection refused"},
		"example.invalid|a.example": {Cert: "stale"},
	}}
	spec := Object{"certificate_name": "a", "domains": []any{"a.example"}, "renewal_window_days": 30, "consumers": []any{
		Object{"kind": "caddy", "name": "edge", "connection_ref": "caddy", "verify_domains": []any{"a.example", "b.example"}},
		Object{"kind": "npm", "name": "proxy", "connection_ref": "npm", "verify_domains": []any{"a.example"}},
		Object{"kind": "cpanel", "name": "host", "connection_ref": "nope", "verify_domains": []any{}},
	}}
	result, err := h.r.runAction(t.Context(), runtime.ResourceKindTLSCertificate, "reconcile", spec, nil, false)
	if err != nil {
		t.Fatal(err)
	}
	reasons := []string{}
	for _, c := range result.Conditions {
		reasons = append(reasons, c.Reason)
	}
	if strings.Join(reasons, ",") != "ConsumerMismatch,ExpiringSoon,ConsumerUnverified,ConsumerUnreachable" {
		t.Fatalf("conditions: %v", reasons)
	}
	status := result.Status.(*runtime.TLSCertificateStatus)
	if len(status.UnreachableConsumers) != 1 || status.UnreachableConsumers[0].Reason != "TLS read of b.example: connection refused" {
		t.Fatalf("unreachable: %+v", status.UnreachableConsumers)
	}
	if status.NotBefore != "1970-01-01T00:00:00Z" {
		t.Errorf("issued %q", status.NotBefore)
	}
	data, _ := json.Marshal(status)
	if strings.Contains(string(data), "matches_expected") || !strings.Contains(string(data), `"certificate_pem":"-----BEGIN CERTIFICATE-----`) {
		t.Fatalf("status shape: %s", data)
	}
}

func TestRenewalDeploysVerifiesAndRollsBack(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		env := tlsEnv(t)
		pki := newTestPKI(t)
		h := issuingHarness(t, env)
		oldChain, oldKey, oldDER := pki.leaf(2, tlsNow.AddDate(0, 0, 5), "a.example")
		h.dialer.certs = map[string][]byte{"old": oldDER}
		h.command.outcomes = map[string]fakeOutcome{
			"ssh snapshot": {StdoutB64: base64.StdEncoding.EncodeToString(edge.Bundle(oldChain, oldKey))},
			"ssh deploy":   {},
		}
		spec := Object{"certificate_name": "a", "domains": []any{"a.example"}, "renewal_window_days": 30, "consumers": []any{
			Object{"kind": "caddy", "name": "edge", "connection_ref": "caddy", "verify_domains": []any{"a.example"}},
		}}

		h.dialer.phases = []map[string]fakeServe{{"edge.example|a.example": {Cert: "old"}}, {"edge.example|a.example": {Cert: "issued"}}}
		result, err := h.r.runAction(verified(t.Context()), runtime.ResourceKindTLSCertificate, "renew", spec, nil, true)
		if err != nil {
			t.Fatal(err)
		}
		status := result.Status.(*runtime.TLSCertificateStatus)
		if status.ArtifactSource != "new_issuance" || !*status.Consumers[0].MatchesExpected || result.Message != "Certificate renewed, deployed, and verified." {
			t.Fatalf("renewal: %+v", status)
		}

		// The new certificate never activates: verification times out and the old one is restored.
		h2 := issuingHarness(t, env)
		h2.dialer.certs, h2.command.outcomes = h.dialer.certs, h.command.outcomes
		_ = os.RemoveAll(filepath.Join(env.ACMEDir, "config"))
		h2.dialer.phases = []map[string]fakeServe{{"edge.example|a.example": {Cert: "old"}}}
		_, err = h2.r.runAction(verified(t.Context()), runtime.ResourceKindTLSCertificate, "renew", spec, nil, true)
		want := "certificate deployment failed, rollback succeeded: 1 of 1 services did not start serving the certificate within 30s: edge still serves the previous certificate at a.example"
		if err == nil || err.Error() != want {
			t.Fatalf("rollback: %v", err)
		}
		if _, err := h2.r.runAction(t.Context(), runtime.ResourceKindTLSCertificate, "renew", spec, nil, true); err == nil {
			t.Fatal("a renewal without a declared verification policy must refuse")
		}
	})
}

func TestCPanelPlanRefusesUnservedNames(t *testing.T) {
	host := sshConnection("cpanel", connections.SSHTransport{Host: "cp.example", User: "acct", Port: "22", HostKey: "ssh-ed25519 AAAA"})
	h := newTLSHarness(t, tlsEnv(t), append(tlsConsumers(), host)...)
	h.command.outcomes["ssh sites"] = fakeOutcome{Stdout: `{"sites":{"a.example":["www.a.example"],"b.example":null}}`}
	consumer := runtime.TLSConsumer{Kind: "cpanel", Name: "host", ConnectionRef: "cpanel", VerifyDomains: []string{"WWW.a.example", "b.example"}, InstallDomains: []string{"a.example"}}
	_, err := h.r.cpanelSitesFor(t.Context(), consumer)
	want := "host would be checked at b.example but installs only on a.example; add them to the target's install list, or leave it empty"
	if err == nil || err.Error() != want {
		t.Fatalf("plan: %v", err)
	}
	consumer.InstallDomains = nil
	sites, err := h.r.cpanelSitesFor(t.Context(), consumer)
	if err != nil || strings.Join(sites, ",") != "a.example,b.example" {
		t.Fatalf("sites: %v %v", sites, err)
	}
}

func TestNPMCertificateIDs(t *testing.T) {
	spec := runtime.TLSCertificateSpec{Consumers: []runtime.TLSConsumer{{Kind: "npm", Name: "one"}, {Kind: "caddy", Name: "edge"}, {Kind: "npm", Name: "two"}}}
	known := npmCertificateIDsOf(spec, lastSeen[runtime.TLSCertificateStatus](Object{"npm_certificate_ids": Object{"two": json.Number("7"), "one": json.Number("5"), "bogus": true}}))
	data, _ := json.Marshal(known)
	if string(data) != `{"one":5,"two":7}` {
		t.Fatalf("ids: %s", data)
	}
	single := npmCertificateIDsOf(runtime.TLSCertificateSpec{Consumers: []runtime.TLSConsumer{{Kind: "npm", Name: "one"}}}, lastSeen[runtime.TLSCertificateStatus](Object{"npm_certificate_id": float64(9)}))
	if len(single) != 1 || single["one"] != 9 {
		t.Fatalf("single: %+v", single)
	}
	if got := npmCertificateIDsOf(spec, lastSeen[runtime.TLSCertificateStatus](Object{"npm_certificate_id": 9.5})); len(got) != 0 {
		t.Fatalf("a float is not an id: %+v", got)
	}
}

func TestCertificateNamesAreCheckedBeforeTheyReachAnOrderOrAPath(t *testing.T) {
	for _, domains := range [][]string{{"a.example", "--server=x"}, {"-d"}, {"a.example\n"}} {
		if _, err := checkedDomains(runtime.TLSCertificateSpec{Domains: domains}); err == nil {
			t.Fatalf("accepted %q", domains)
		}
	}
	if got, err := checkedDomains(runtime.TLSCertificateSpec{Domains: []string{"a.example", "*.a.example"}}); err != nil || len(got) != 2 {
		t.Fatalf("%v %v", got, err)
	}
	r := New(runtime.Environment{ACMEDir: "/acme"}, supplied(), &fakeHTTP{})
	for _, name := range []string{"../escape", "-x", "A", ""} {
		if _, err := r.lineagePath(runtime.TLSCertificateSpec{CertificateName: name}); err == nil {
			t.Fatalf("accepted %q", name)
		}
	}
}

// A renewal is verified only when every consumer was read and serves the
// new certificate. One matching consumer never vouches for another
// that was unreachable or had nothing to check.
func TestRenewalNotVerifiedWhileAConsumerIsUnreadOrUnchecked(t *testing.T) {
	caddy := Object{"kind": "caddy", "name": "edge", "connection_ref": "caddy", "verify_domains": []any{"a.example"}}
	cases := []struct {
		name   string
		second Object
		served map[string]fakeServe
		reason string
	}{
		{"unreachable consumer", Object{"kind": "caddy", "name": "mirror", "connection_ref": "caddy", "verify_domains": []any{"b.example"}},
			map[string]fakeServe{"edge.example|a.example": {Cert: "issued"}}, "mirror could not be read at b.example"},
		{"unchecked consumer", Object{"kind": "caddy", "name": "mirror", "connection_ref": "caddy", "verify_domains": []any{}},
			map[string]fakeServe{"edge.example|a.example": {Cert: "issued"}}, "mirror has no verification domain"},
		{"stale consumer", Object{"kind": "caddy", "name": "mirror", "connection_ref": "caddy", "verify_domains": []any{"b.example"}},
			map[string]fakeServe{"edge.example|a.example": {Cert: "issued"}, "edge.example|b.example": {Cert: "old"}}, "mirror still serves the previous certificate at b.example"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				pki := newTestPKI(t)
				h := issuingHarness(t, tlsEnv(t))
				oldChain, oldKey, oldDER := pki.leaf(2, tlsNow.AddDate(0, 0, 5), "a.example", "b.example")
				h.dialer.certs = map[string][]byte{"old": oldDER}
				h.command.outcomes = map[string]fakeOutcome{
					"ssh snapshot": {StdoutB64: base64.StdEncoding.EncodeToString(edge.Bundle(oldChain, oldKey))},
					"ssh deploy":   {},
				}
				h.dialer.phases = []map[string]fakeServe{{"edge.example|a.example": {Cert: "old"}, "edge.example|b.example": {Cert: "old"}}, c.served}
				spec := Object{"certificate_name": "a", "domains": []any{"a.example", "b.example"}, "renewal_window_days": 30, "consumers": []any{caddy, c.second}}
				_, err := h.r.runAction(verified(t.Context()), runtime.ResourceKindTLSCertificate, "renew", spec, nil, true)
				if err == nil || !strings.Contains(err.Error(), "rollback succeeded") || !strings.Contains(err.Error(), c.reason) {
					t.Fatalf("%v", err)
				}
			})
		})
	}
}

func TestConsumersServe(t *testing.T) {
	spec := runtime.TLSCertificateSpec{Consumers: []runtime.TLSConsumer{{Name: "edge"}, {Name: "mirror"}}}
	read := func(consumer, fingerprint string) runtime.TLSObservation {
		return runtime.TLSObservation{Consumer: consumer, FingerprintSha256: fingerprint}
	}
	cases := []struct {
		name   string
		status runtime.TLSCertificateStatus
		want   bool
	}{
		{"every consumer serves it", runtime.TLSCertificateStatus{Consumers: []runtime.TLSObservation{read("edge", "new"), read("mirror", "new")}}, true},
		{"one unread", runtime.TLSCertificateStatus{Consumers: []runtime.TLSObservation{read("edge", "new")}}, false},
		{"one unreachable", runtime.TLSCertificateStatus{Consumers: []runtime.TLSObservation{read("edge", "new"), read("mirror", "new")}, UnreachableConsumers: []runtime.TLSUnreachable{{Consumer: "mirror", Domain: "c.example"}}}, false},
		{"one stale", runtime.TLSCertificateStatus{Consumers: []runtime.TLSObservation{read("edge", "new"), read("mirror", "old")}}, false},
		{"all serve another", runtime.TLSCertificateStatus{Consumers: []runtime.TLSObservation{read("edge", "old"), read("mirror", "old")}}, false},
	}
	for _, c := range cases {
		if got := consumersServe(spec, &c.status, "new"); got != c.want {
			t.Errorf("%s: %v", c.name, got)
		}
	}
}

// A TLS read that fails says why in Go's words, never with an exception name.
func TestTLSReadFailuresAreClassified(t *testing.T) {
	cases := []struct {
		err  error
		want string
	}{
		{&net.DNSError{Err: "no such host", Name: "x"}, "name does not resolve"},
		{&net.OpError{Op: "dial", Err: syscall.ECONNREFUSED}, "connection refused"},
		{context.DeadlineExceeded, "timed out"},
		{errors.New("other"), "connection failed"},
	}
	for _, c := range cases {
		if got := dialFailure(c.err); got.Error() != c.want || !errors.Is(got, c.err) {
			t.Errorf("%v: %q", c.err, got)
		}
	}
	if got := handshakeFailure(x509.UnknownAuthorityError{}); got.Error() != "certificate not trusted for this name" {
		t.Errorf("%q", got)
	}
	if got := handshakeFailure(io.EOF); got.Error() != "connection closed during handshake" {
		t.Errorf("%q", got)
	}
}

// The TLS observer verifies chain and name against the configured roots: a
// certificate the controller does not trust is refused, one it does is read.
func TestTLSObserverVerifiesTheServedCertificate(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer server.Close()
	address := server.Listener.Addr().String()
	_, err := NetTLSDialer{}.peerAt(t.Context(), "example.com", address)
	var read *tlsReadError
	if !errors.As(err, &read) || read.reason != "certificate not trusted for this name" {
		t.Fatalf("untrusted: %v", err)
	}
	caFile := filepath.Join(t.TempDir(), "ca.pem")
	_ = os.WriteFile(caFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0o600)
	der, err := NetTLSDialer{CAFile: caFile}.peerAt(t.Context(), "example.com", address)
	if err != nil || len(der) == 0 {
		t.Fatalf("trusted: %v", err)
	}
	if _, err := (NetTLSDialer{CAFile: caFile}).peerAt(t.Context(), "other.example", address); !errors.As(err, &read) {
		t.Fatalf("a name the certificate does not cover is refused: %v", err)
	}
}

func TestTLSFailureStagePrecedence(t *testing.T) {
	cases := []struct {
		name     string
		classify func(error) *tlsReadError
		cause    error
		want     string
	}{
		{"DNS before timeout", dialFailure, errors.Join(&net.DNSError{Err: "missing", Name: "example.com"}, context.DeadlineExceeded), "name does not resolve"},
		{"refused before reset", dialFailure, errors.Join(syscall.ECONNREFUSED, syscall.ECONNRESET), "connection refused"},
		{"certificate before reset", handshakeFailure, errors.Join(x509.UnknownAuthorityError{}, syscall.ECONNRESET), "certificate not trusted for this name"},
		{"closed before timeout", handshakeFailure, errors.Join(io.EOF, context.DeadlineExceeded), "connection closed during handshake"},
		{"TCP reset before timeout", dialFailure, errors.Join(syscall.ECONNRESET, context.DeadlineExceeded), "connection reset"},
		{"TLS reset before timeout", handshakeFailure, errors.Join(syscall.ECONNRESET, context.DeadlineExceeded), "connection reset"},
		{"TLS timeout", handshakeFailure, context.DeadlineExceeded, "timed out"},
		{"TLS fallback", handshakeFailure, errors.New("unknown"), "handshake failed"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got := c.classify(c.cause)
			if got.Error() != c.want || !errors.Is(got, c.cause) {
				t.Fatalf("classification = %q, want %q with preserved cause", got, c.want)
			}
		})
	}
}

// An uploaded certificate is installed with the key the worker opened from
// its sealed slot, only read once a target serves it, and refused when that
// slot did not arrive opened.
func TestAnUploadedCertificateInstallsTheKeyOpenedFromItsSlot(t *testing.T) {
	pki := newTestPKI(t)
	chain, key, der := pki.leaf(3, tlsNow.AddDate(0, 0, 90), "a.example")
	spec := func(secrets map[string]string) Object {
		return Object{"certificate_name": "a", "consumers": []any{
			Object{"kind": "caddy", "name": "edge", "connection_ref": "caddy", "verify_domains": []any{"a.example"}},
		}, "material": runtime.OpenedMaterial{Fullchain: string(chain), Domains: []string{"a.example"}, Secrets: secrets}}
	}

	h := newTLSHarness(t, tlsEnv(t), tlsConsumers()...)
	h.command.outcomes = map[string]fakeOutcome{"ssh deploy": {}}
	h.dialer.certs, h.dialer.phases = map[string][]byte{"a": der}, []map[string]fakeServe{{}, {"edge.example|a.example": {Cert: "a"}}}
	for range 2 {
		if _, err := h.r.runAction(t.Context(), runtime.ResourceKindTLSUploadedCertificate, "reconcile", spec(map[string]string{uploadedKeySlot: string(key)}), nil, true); err != nil {
			t.Fatal(err)
		}
	}
	if h.dialer.deployments() != 1 {
		t.Fatalf("a certificate a target already serves was installed again: %v", h.http.requests)
	}
	deployed := false
	for _, call := range h.http.requests {
		if call.method == "SSH" && call.payload.(Object)["operation"] == "deploy" {
			entries := call.payload.(Object)["input"].(Object)["tar"].([]Object)
			deployed = entries[1]["name"] == "privkey.pem" && entries[1]["content"] == string(key)
		}
	}
	if !deployed {
		t.Fatalf("the opened key was not installed: %v", h.http.requests)
	}

	for name, secrets := range map[string]map[string]string{"no slot": {}, "another slot": {"env:EXAMPLE": string(key)}} {
		_, err := h.r.runAction(t.Context(), runtime.ResourceKindTLSUploadedCertificate, "reconcile", spec(secrets), nil, false)
		if err == nil || !strings.Contains(err.Error(), "upload it again") {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// The expiry condition words a count of days as HQ's moments.expiry_words
// does, a past one as past: both read the one table in
// testdata/expiry-words.json.
func TestTLSConditionsWordAnExpiryAsHQDoes(t *testing.T) {
	data, err := os.ReadFile("testdata/expiry-words.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Days  int    `json:"days"`
		Words string `json:"words"`
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	for _, tc := range cases {
		// A window as long as the count, so every case raises the condition.
		spec := runtime.TLSCertificateSpec{RenewalWindowDays: max(tc.Days, 0)}
		conditions := tlsConditions(spec, nil, nil, nil, tc.Days)
		if len(conditions) != 1 || conditions[0].Reason != "ExpiringSoon" {
			t.Fatalf("%d days: conditions %+v", tc.Days, conditions)
		}
		if got := conditions[0].Message; got != "A certificate a site serves "+tc.Words+"." {
			t.Errorf("%d days: %q, want it to say %q", tc.Days, got, tc.Words)
		}
	}
}
