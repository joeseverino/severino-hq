package providers

import (
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rsa"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/big"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

// The account certbot registered is carried over once, into the controller's
// own key file, so the certificate authority keeps seeing the same account.
// Once that file exists this import is never read again.

// certbotAccountDir is where certbot kept its accounts for a directory:
// config/accounts/<host><path>/<account id>/. Empty when the address would
// name a path outside that tree.
func certbotAccountDir(acmeDir, directory string) string {
	parsed, err := url.Parse(directory)
	if err != nil || parsed.Host == "" {
		return ""
	}
	root := filepath.Join(acmeDir, "config", "accounts")
	dir := filepath.Join(root, parsed.Host+parsed.Path)
	if relative, err := filepath.Rel(root, dir); err != nil || relative == "." || strings.HasPrefix(relative, "..") {
		return ""
	}
	return dir
}

// certbotAccountKey is the key of the account certbot registered with this
// directory. Nil when certbot never registered one; an error when it
// registered several, because which one HQ's certificates belong to is the
// operator's call.
func certbotAccountKey(acmeDir, directory string) (crypto.Signer, error) {
	dir := certbotAccountDir(acmeDir, directory)
	if dir == "" {
		return nil, nil
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return nil, nil
	}
	found := []string{}
	for _, entry := range entries {
		path := filepath.Join(dir, entry.Name(), "private_key.json")
		if info, err := os.Lstat(path); err == nil && info.Mode().IsRegular() {
			found = append(found, path)
		}
	}
	slices.Sort(found)
	switch len(found) {
	case 0:
		return nil, nil
	case 1:
	default:
		return nil, &ProviderError{Message: fmt.Sprintf("certbot left %d accounts for %s; keep the one HQ's certificates belong to and remove the others", len(found), directory)}
	}
	data, err := os.ReadFile(found[0])
	if err != nil {
		return nil, &ProviderError{Message: "certbot's account key could not be read", Err: err}
	}
	key, err := parseJWK(data)
	if err != nil {
		return nil, &ProviderError{Message: "certbot's account key is not a private key HQ can use", Err: err}
	}
	return key, nil
}

// jsonWebKey is the members of a private JWK (RFC 7517, 7518) certbot writes.
type jsonWebKey struct {
	Kty string `json:"kty"`
	N   string `json:"n"`
	E   string `json:"e"`
	D   string `json:"d"`
	P   string `json:"p"`
	Q   string `json:"q"`
	Crv string `json:"crv"`
	X   string `json:"x"`
	Y   string `json:"y"`
}

func jwkNumber(value string) (*big.Int, error) {
	data, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(value, "="))
	if err != nil || len(data) == 0 {
		return nil, errors.New("a key member is not base64url")
	}
	return new(big.Int).SetBytes(data), nil
}

// parseJWK reads an RSA or EC private key in JWK form.
func parseJWK(data []byte) (crypto.Signer, error) {
	var jwk jsonWebKey
	if err := json.Unmarshal(data, &jwk); err != nil {
		return nil, err
	}
	switch jwk.Kty {
	case "RSA":
		return rsaJWK(jwk)
	case "EC":
		return ecJWK(jwk)
	}
	return nil, fmt.Errorf("key type %q", jwk.Kty)
}

func rsaJWK(jwk jsonWebKey) (crypto.Signer, error) {
	numbers := map[string]*big.Int{}
	for name, value := range map[string]string{"n": jwk.N, "e": jwk.E, "d": jwk.D, "p": jwk.P, "q": jwk.Q} {
		number, err := jwkNumber(value)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", name, err)
		}
		numbers[name] = number
	}
	if !numbers["e"].IsInt64() || numbers["e"].Int64() > math.MaxInt32 {
		return nil, errors.New("exponent out of range")
	}
	key := &rsa.PrivateKey{
		N: numbers["n"], E: int(numbers["e"].Int64()),
		D:      numbers["d"],
		Primes: []*big.Int{numbers["p"], numbers["q"]},
	}
	if err := key.Validate(); err != nil {
		return nil, err
	}
	key.Precompute()
	return key, nil
}

func ecJWK(jwk jsonWebKey) (crypto.Signer, error) {
	curves := map[string]elliptic.Curve{"P-256": elliptic.P256(), "P-384": elliptic.P384(), "P-521": elliptic.P521()}
	curve, ok := curves[jwk.Crv]
	if !ok {
		return nil, fmt.Errorf("curve %q", jwk.Crv)
	}
	d, err := jwkNumber(jwk.D)
	if err != nil {
		return nil, err
	}
	size := (curve.Params().BitSize + 7) / 8
	if len(d.Bytes()) > size {
		return nil, errors.New("private scalar out of range")
	}
	key, err := ecdsa.ParseRawPrivateKey(curve, d.FillBytes(make([]byte, size)))
	if err != nil {
		return nil, err
	}
	x, xErr := jwkNumber(jwk.X)
	y, yErr := jwkNumber(jwk.Y)
	if xErr != nil || yErr != nil {
		return nil, errors.New("public point unreadable")
	}
	public, err := key.PublicKey.Bytes()
	if err != nil {
		return nil, err
	}
	expected := append(append([]byte{4}, x.FillBytes(make([]byte, size))...), y.FillBytes(make([]byte, size))...)
	if string(public) != string(expected) {
		return nil, errors.New("public point does not match the private scalar")
	}
	return key, nil
}
