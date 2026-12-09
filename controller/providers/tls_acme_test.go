package providers

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/tls"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// issuanceSpec covers a name and its wildcard: two authorizations, one
// challenge record name.
var issuanceSpec = TLSCertificateSpec{CertificateName: "a", Domains: []string{"a.example", "*.a.example"}}

type issuance struct {
	r       *Registry
	dns     *dnsFake
	acmeDir string
}

// acmeClientFor reaches an authority outside the test's synctest bubble. Its
// connections close after each answer, so none outlives the bubble.
func acmeClientFor() *http.Client {
	return &http.Client{Transport: &http.Transport{DisableKeepAlives: true, TLSClientConfig: &tls.Config{RootCAs: authorityRoots}}}
}

// newIssuance is a Registry whose DNS connection reaches a stateful Cloudflare
// fake and whose ACME connection reaches the validating authority.
func newIssuance(t *testing.T) *issuance {
	t.Helper()
	dns, dnsURL, reachDNS := newDNSFake(t)
	env := tlsEnv(t)
	if err := os.MkdirAll(env.ACMEDir, 0o700); err != nil {
		t.Fatal(err)
	}
	client, err := runtime.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	reachDNS(client.Transport.(*http.Transport))
	r := New(env, supplied(
		apiTokenConnection(runtime.ConnectionProviderCloudflareAPI, "cloudflare", dnsURL, "synthetic"),
		acmeConnection("acme", "ops@example.test", validating.directory),
	), client)
	r.Now = func() time.Time { return tlsNow }
	r.ACMEHTTP = acmeClientFor()
	return &issuance{r: r, dns: dns, acmeDir: env.ACMEDir}
}

func (f *issuance) lineageDir(t *testing.T) string {
	t.Helper()
	dir, err := f.r.lineagePath(issuanceSpec)
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

// certbotLineage lays out a lineage the way certbot left one: live/ names
// links into archive/.
func (f *issuance) certbotLineage(t *testing.T, fullchain, privateKey []byte) {
	t.Helper()
	archive := filepath.Join(f.acmeDir, "config", "archive", "a")
	live := f.lineageDir(t)
	for _, dir := range []string{archive, live} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	for name, data := range map[string][]byte{"fullchain": fullchain, "privkey": privateKey, "cert": fullchain, "chain": fullchain} {
		_ = os.WriteFile(filepath.Join(archive, name+"1.pem"), data, 0o600)
		if err := os.Symlink(filepath.Join("..", "..", "archive", "a", name+"1.pem"), filepath.Join(live, name+".pem")); err != nil {
			t.Fatal(err)
		}
	}
}

// stagedLeftovers is anything a save left beside the lineage.
func (f *issuance) stagedLeftovers(t *testing.T) []string {
	t.Helper()
	found, _ := filepath.Glob(filepath.Join(filepath.Dir(f.lineageDir(t)), ".*"))
	return found
}

func TestIssuanceSavesALineageAndRemovesItsChallenges(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		f := newIssuance(t)
		oldChain, oldKey, _ := newTestPKI(t).leaf(2, tlsNow.AddDate(0, 0, 5), "a.example", "*.a.example")
		f.certbotLineage(t, oldChain, oldKey)

		fullchain, privateKey, err := f.r.issueCertificate(t.Context(), issuanceSpec)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := validateCertificate(fullchain, privateKey, issuanceSpec.Domains); err != nil {
			t.Fatalf("issued: %v", err)
		}
		if bytes.Count(fullchain, []byte("BEGIN CERTIFICATE")) < 2 {
			t.Fatal("the saved chain is the leaf alone")
		}
		savedChain, savedKey, err := readLineage(f.lineageDir(t))
		if err != nil || !bytes.Equal(savedChain, fullchain) || !bytes.Equal(savedKey, privateKey) {
			t.Fatalf("the lineage is not what was issued: %v", err)
		}
		entries, _ := os.ReadDir(f.lineageDir(t))
		modes := map[string]os.FileMode{}
		for _, entry := range entries {
			info, _ := entry.Info()
			modes[entry.Name()] = info.Mode()
		}
		if len(modes) != 2 || modes["fullchain.pem"] != 0o644 || modes["privkey.pem"] != 0o600 {
			t.Fatalf("lineage files: %v", modes)
		}
		if left := f.stagedLeftovers(t); len(left) != 0 {
			t.Fatalf("left beside the lineage: %v", left)
		}
		// A name and its wildcard are proved by two records under one name.
		if len(f.dns.created) != 2 || !slices.Equal(slices.Sorted(slices.Values(f.dns.created)), slices.Sorted(slices.Values(f.dns.deleted))) || f.dns.remaining() != 0 {
			t.Fatalf("challenge records: created %v, deleted %v", f.dns.created, f.dns.deleted)
		}
		// No credential is written to the ACME state.
		_ = filepath.WalkDir(f.acmeDir, func(path string, _ os.DirEntry, _ error) error {
			if data, err := os.ReadFile(path); err == nil && bytes.Contains(data, []byte("synthetic")) {
				t.Fatalf("%s holds the Cloudflare token", path)
			}
			return nil
		})
	})
}

// The records get the configured wait once, however many names the order
// proves, and the longest wait the setting accepts still ends in a
// certificate; the authority's own polling adds seconds, never a second wait.
func TestIssuanceWaitsOnceForPropagation(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		f := newIssuance(t)
		f.r.Env.ACMEPropagationSeconds = "3600"
		start := time.Now()
		if _, _, err := f.r.issueCertificate(t.Context(), issuanceSpec); err != nil {
			t.Fatal(err)
		}
		if waited := time.Since(start); waited < time.Hour || waited >= 2*time.Hour {
			t.Fatalf("propagation wait: %v", waited)
		}
	})
	synctest.Test(t, func(t *testing.T) {
		challenges := (&Registry{}).challenges(time.Minute)
		ctx, cancel := context.WithCancel(t.Context())
		cancel()
		if _, err := challenges.wait(ctx, "", "", "", nil); err == nil {
			t.Fatal("a cancelled order still waited")
		}
	})
}

func TestIssuanceRegistersANewAccountOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		f := newIssuance(t)
		if _, _, err := f.r.issueCertificate(t.Context(), issuanceSpec); err != nil {
			t.Fatal(err)
		}
		path := accountKeyPath(f.acmeDir, validating.directory)
		info, err := os.Stat(path)
		if err != nil || info.Mode().Perm() != 0o600 {
			t.Fatalf("account key: %v %v", info, err)
		}
		data, _ := os.ReadFile(path)
		key, err := edge.FirstPrivateKey(data)
		if err != nil {
			t.Fatal(err)
		}
		if _, ok := key.(*ecdsa.PrivateKey); !ok {
			t.Fatalf("account key is %T", key)
		}
		account, _ := validating.store.GetAccountByKey(key.Public())
		if account == nil || !slices.Equal(account.Contact, []string{"mailto:ops@example.test"}) {
			t.Fatalf("the account registered is not the key saved: %+v", account)
		}
		// The next issuance signs in with the saved key: the same account orders again.
		if _, _, err := f.r.issueCertificate(t.Context(), issuanceSpec); err != nil {
			t.Fatal(err)
		}
		if orders := validating.store.GetOrdersByAccountID(account.ID); len(orders) != 2 {
			t.Fatalf("the second issuance ordered as another account: %d orders", len(orders))
		}
	})
}

// A failure at any step leaves the lineage that was there, or none, and no
// challenge record behind.
func TestFailedIssuanceLeavesNoPartialLineage(t *testing.T) {
	refused := TLSCertificateSpec{CertificateName: "a", Domains: []string{"refused.example"}}
	if err := validating.store.AddBlockedDomain(refused.Domains[0]); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		name    string
		spec    TLSCertificateSpec
		prepare func(*issuance)
		want    string
		records int
	}{
		{"order refused", refused, func(*issuance) {}, "did not issue the certificate", 0},
		{"record refused", issuanceSpec, func(f *issuance) { f.dns.refuseCreate = 1 }, "record refused", 1},
		{"challenge not answered", issuanceSpec, func(f *issuance) { f.dns.unanswered = true }, "did not issue the certificate", 2},
	}
	for _, c := range cases {
		for _, existing := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/existing=%v", c.name, existing), func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					f := newIssuance(t)
					oldChain, oldKey, _ := newTestPKI(t).leaf(2, tlsNow.AddDate(0, 0, 5), c.spec.Domains...)
					if existing {
						f.certbotLineage(t, oldChain, oldKey)
					}
					c.prepare(f)
					_, _, err := f.r.issueCertificate(t.Context(), c.spec)
					if err == nil || !strings.Contains(err.Error(), c.want) {
						t.Fatalf("error: %v", err)
					}
					if len(f.dns.created) != c.records || len(f.dns.deleted) != c.records || f.dns.remaining() != 0 {
						t.Fatalf("challenge records: created %v, deleted %v", f.dns.created, f.dns.deleted)
					}
					chain, key, readErr := readLineage(f.lineageDir(t))
					if existing && (readErr != nil || !bytes.Equal(chain, oldChain) || !bytes.Equal(key, oldKey)) {
						t.Fatalf("the previous lineage changed: %v", readErr)
					}
					if !existing && !os.IsNotExist(readErr) {
						t.Fatalf("a lineage appeared: %v", readErr)
					}
					if left := f.stagedLeftovers(t); len(left) != 0 {
						t.Fatalf("left beside the lineage: %v", left)
					}
				})
			})
		}
	}
}

// A certificate that does not cover the spec's names is never saved.
func TestIssuedCertificateIsCheckedBeforeItIsSaved(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "live", "a")
	pki := newTestPKI(t)
	chain, key, _ := pki.leaf(2, tlsNow.AddDate(0, 3, 0), "a.example")
	if err := saveIssued(dir, issued{fullchain: chain, privateKey: key}, []string{"a.example", "b.example"}); err == nil {
		t.Fatal("a certificate short of a name was saved")
	}
	_, other, _ := pki.leaf(3, tlsNow.AddDate(0, 3, 0), "a.example")
	if err := saveIssued(dir, issued{fullchain: chain, privateKey: other}, []string{"a.example"}); err == nil {
		t.Fatal("a certificate with another key was saved")
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("a lineage appeared: %v", err)
	}
}

// When the certificate was issued but a record could not be removed, the
// certificate is kept and the failure is still reported: the next renewal
// resumes from the saved lineage.
func TestIssuanceKeepsTheCertificateWhenCleanupFails(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		f := newIssuance(t)
		f.dns.refuseDelete = true
		_, _, err := f.r.issueCertificate(t.Context(), issuanceSpec)
		if err == nil || !strings.Contains(err.Error(), "the challenge record _acme-challenge.a.example could not be removed") {
			t.Fatalf("error: %v", err)
		}
		chain, key, readErr := readLineage(f.lineageDir(t))
		if readErr != nil {
			t.Fatal(readErr)
		}
		if _, err := validateCertificate(chain, key, issuanceSpec.Domains); err != nil {
			t.Fatal(err)
		}
	})
}

// A setting or state the controller cannot use stops issuance before the
// authority or Cloudflare is asked.
func TestIssuanceRefusesWhatItCannotUse(t *testing.T) {
	asked := func(f *issuance) bool {
		_, err := os.Stat(accountKeyPath(f.acmeDir, validating.directory))
		return err == nil || len(f.dns.created) != 0
	}
	for _, value := range []string{"soon", "-1", "3601"} {
		f := newIssuance(t)
		f.r.Env.ACMEPropagationSeconds = value
		if _, _, err := f.r.issueCertificate(t.Context(), issuanceSpec); err == nil || !strings.Contains(err.Error(), "ACME_PROPAGATION_SECONDS") {
			t.Fatalf("%q: %v", value, err)
		}
		if asked(f) {
			t.Fatalf("%q: something was asked before the setting was read", value)
		}
	}
	if os.Getuid() == 0 {
		return // root writes anywhere
	}
	f := newIssuance(t)
	_ = os.Chmod(f.acmeDir, 0o500)
	t.Cleanup(func() {
		if err := os.Chmod(f.acmeDir, 0o700); err != nil {
			t.Error(err)
		}
	})
	if _, _, err := f.r.issueCertificate(t.Context(), issuanceSpec); err == nil || err.Error() != "ACME state directory is not writable" {
		t.Fatalf("%v", err)
	}
	if asked(f) {
		t.Fatal("the authority was asked")
	}
}
