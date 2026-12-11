package providers

import (
	"crypto"
	"crypto/mldsa"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// HQ's manager client proves itself to Pocket ID with a federated client
// credential (https://pocket-id.org/docs/guides/oidc-client-authentication):
// an assertion signed with an ML-DSA-65 key this controller generates on
// first use and keeps in its own state. The operator registers the client by
// hand, pinning the key's public half, so Pocket ID fetches nothing and no
// secret exists anywhere.

// pocketIDAssertionType is RFC 7523's client assertion type, the one Pocket ID
// reads (backend/internal/oidc/federated_client_auth.go).
const pocketIDAssertionType = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

// pocketIDAssertionLife is how long an assertion stands: one token request,
// within Pocket ID's 30 seconds of leeway.
const pocketIDAssertionLife = time.Minute

// pocketIDKeyFile is where this controller keeps its key for one client of
// one Pocket ID, so each client it signs for holds a key of its own: in the
// one directory of its own a pass may write and that outlives it (ACMEDir),
// named by a digest so no part of an address or an id becomes a path.
func (r *Registry) pocketIDKeyFile(issuer, client string) (string, error) {
	if r.Env.ACMEDir == "" {
		return "", &ProviderError{Message: "this run keeps no keys of its own, so it cannot sign for Pocket ID"}
	}
	digest := sha256.Sum256([]byte(issuer + "\x00" + client))
	return filepath.Join(r.Env.ACMEDir, "pocket-id", hex.EncodeToString(digest[:8])+".seed"), nil
}

// pocketIDKey is the key client signs with at issuer. Where there is none
// yet, generate makes and keeps one; a plan leaves it absent (nil).
func (r *Registry) pocketIDKey(issuer, client string, generate bool) (*mldsa.PrivateKey, error) {
	path, err := r.pocketIDKeyFile(issuer, client)
	if err != nil {
		return nil, err
	}
	seed, err := os.ReadFile(path)
	switch {
	case err == nil:
		return mldsa.NewPrivateKey(mldsa.MLDSA65(), seed)
	case !errors.Is(err, os.ErrNotExist):
		return nil, &ProviderError{Message: "the Pocket ID key could not be read", Err: err}
	case !generate:
		return nil, nil
	}
	key, err := mldsa.GenerateKey(mldsa.MLDSA65())
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, &ProviderError{Message: "the Pocket ID key could not be saved", Err: err}
	}
	if err := atomicfile.WriteFile(path, key.Bytes(), 0o600); err != nil {
		return nil, &ProviderError{Message: "the Pocket ID key could not be saved", Err: err}
	}
	return key, nil
}

// pocketIDPublic is a key's public half as the JWK Pocket ID pins, with its
// id: the RFC 7638 thumbprint, and alg, which Pocket ID's verifier needs on an
// ML-DSA key (jwx v4 jws/mldsa.go).
func pocketIDPublic(key *mldsa.PrivateKey) (json.RawMessage, string, error) {
	public := jose.JSONWebKey{Key: key.PublicKey(), Algorithm: string(jose.MLDSA65), Use: "sig"}
	thumbprint, err := public.Thumbprint(crypto.SHA256)
	if err != nil {
		return nil, "", err
	}
	public.KeyID = base64.RawURLEncoding.EncodeToString(thumbprint)
	encoded, err := public.MarshalJSON()
	return encoded, public.KeyID, err
}

// pocketIDAssertion is one client assertion of the manager to Pocket ID at
// issuer: HQ, by its address (origin), is its issuer, since Pocket ID trusts a
// federated credential's issuer by its URL, and the manager, which it names,
// its subject; Pocket ID is its audience, and its jti unique, which the
// credential's replay protection holds Pocket ID to.
func pocketIDAssertion(key *mldsa.PrivateKey, origin, manager, issuer string, now time.Time) (string, error) {
	if origin == "" {
		return "", &ProviderError{Message: "HQ names no address of its own, which its manager client's assertion names as issuer"}
	}
	_, kid, err := pocketIDPublic(key)
	if err != nil {
		return "", err
	}
	signer, err := jose.NewSigner(jose.SigningKey{Algorithm: jose.MLDSA65, Key: key}, (&jose.SignerOptions{}).WithType("JWT").WithHeader("kid", kid))
	if err != nil {
		return "", err
	}
	claims := jwt.Claims{
		Issuer:   origin,
		Subject:  manager,
		Audience: jwt.Audience{issuer},
		IssuedAt: jwt.NewNumericDate(now),
		Expiry:   jwt.NewNumericDate(now.Add(pocketIDAssertionLife)),
		ID:       rand.Text(),
	}
	return jwt.Signed(signer).Claims(claims).Serialize()
}
