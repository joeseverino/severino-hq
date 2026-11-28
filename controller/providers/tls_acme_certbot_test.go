package providers

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"math/big"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"testing/synctest"

	"github.com/joeseverino/severino-hq/controller/edge"
)

// rsaJWKJSON is a private RSA key as certbot's private_key.json holds it.
func rsaJWKJSON(key *rsa.PrivateKey) []byte {
	encode := func(n *big.Int) string { return base64.RawURLEncoding.EncodeToString(n.Bytes()) }
	key.Precompute()
	data, _ := json.Marshal(map[string]string{
		"kty": "RSA", "n": encode(key.N), "e": encode(big.NewInt(int64(key.E))), "d": encode(key.D),
		"p": encode(key.Primes[0]), "q": encode(key.Primes[1]),
		"dp": encode(key.Precomputed.Dp), "dq": encode(key.Precomputed.Dq), "qi": encode(key.Precomputed.Qinv),
	})
	return data
}

func TestIssuanceKeepsCertbotsAccount(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		f := newIssuance(t)
		key, err := rsa.GenerateKey(rand.Reader, 2048)
		if err != nil {
			t.Fatal(err)
		}
		directory, _ := url.Parse(validating.directory)
		accountDir := filepath.Join(f.acmeDir, "config", "accounts", directory.Host, strings.TrimPrefix(directory.Path, "/"), "3f2a9c")
		_ = os.MkdirAll(accountDir, 0o700)
		if err := os.WriteFile(filepath.Join(accountDir, "private_key.json"), rsaJWKJSON(key), 0o400); err != nil {
			t.Fatal(err)
		}

		if _, _, err := f.r.issueCertificate(t.Context(), issuanceSpec); err != nil {
			t.Fatal(err)
		}
		if account, _ := validating.store.GetAccountByKey(&key.PublicKey); account == nil {
			t.Fatal("certbot's account was not the one used")
		}
		data, _ := os.ReadFile(accountKeyPath(f.acmeDir, validating.directory))
		saved, err := edge.FirstPrivateKey(data)
		if err != nil || !key.PublicKey.Equal(saved.Public()) {
			t.Fatalf("the controller did not keep certbot's key: %v", err)
		}
	})
}

func TestCertbotsAccountIsUsedOnlyWhenThereIsOne(t *testing.T) {
	dir := t.TempDir()
	directory := "https://acme.example/directory"
	if key, err := certbotAccountKey(dir, directory); key != nil || err != nil {
		t.Fatalf("none: %v %v", key, err)
	}
	for _, id := range []string{"one", "two"} {
		path := filepath.Join(dir, "config", "accounts", "acme.example", "directory", id)
		_ = os.MkdirAll(path, 0o700)
		_ = os.WriteFile(filepath.Join(path, "private_key.json"), []byte(`{"kty":"RSA"}`), 0o600)
	}
	if _, err := certbotAccountKey(dir, directory); err == nil || !strings.Contains(err.Error(), "certbot left 2 accounts") {
		t.Fatalf("several: %v", err)
	}
	if got := certbotAccountDir(dir, "https://acme.example/../../../outside"); got != "" {
		t.Fatalf("a directory address named a path outside the accounts: %s", got)
	}
}

func TestParseJWK(t *testing.T) {
	ec, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	raw, _ := ec.Bytes()
	public, _ := ec.PublicKey.Bytes()
	encode := base64.RawURLEncoding.EncodeToString
	data, _ := json.Marshal(map[string]string{"kty": "EC", "crv": "P-256", "d": encode(raw), "x": encode(public[1:33]), "y": encode(public[33:])})
	key, err := parseJWK(data)
	if err != nil || !ec.PublicKey.Equal(key.Public()) {
		t.Fatalf("EC: %v", err)
	}
	other, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	otherPublic, _ := other.PublicKey.Bytes()
	mismatched, _ := json.Marshal(map[string]string{"kty": "EC", "crv": "P-256", "d": encode(raw), "x": encode(otherPublic[1:33]), "y": encode(otherPublic[33:])})
	for name, data := range map[string][]byte{
		"mismatched point": mismatched,
		"unknown type":     []byte(`{"kty":"oct","k":"AAAA"}`),
		"broken RSA":       []byte(`{"kty":"RSA","n":"AQAB","e":"AQAB","d":"AQAB","p":"Aw","q":"Bw"}`),
		"not JSON":         []byte(`not json`),
	} {
		if _, err := parseJWK(data); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	rsaKey, _ := rsa.GenerateKey(rand.Reader, 2048)
	if key, err := parseJWK(rsaJWKJSON(rsaKey)); err != nil || !rsaKey.PublicKey.Equal(key.Public()) {
		t.Fatalf("RSA: %v", err)
	}
}
