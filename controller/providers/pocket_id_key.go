package providers

import (
	"bufio"
	"context"
	"crypto"
	"crypto/mldsa"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"time"

	jose "github.com/go-jose/go-jose/v4"
	"github.com/go-jose/go-jose/v4/jwt"

	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
)

// HQ's manager client proves itself to Pocket ID with a federated client
// credential (https://pocket-id.org/docs/guides/oidc-client-authentication):
// an assertion signed with a key the operator registered by hand, pinning
// its public half, so Pocket ID fetches nothing and no secret exists
// anywhere. What holds the key is the host's choice (runtime.Environment's
// ClientKey): the host's TPM, whose signer mints each assertion whole
// (pocketIDSigner), or an ML-DSA-65 key this controller generates on first
// use and keeps in its own state (pocketIDFileKey).

// pocketIDAssertionType is RFC 7523's client assertion type, the one Pocket ID
// reads (backend/internal/oidc/federated_client_auth.go).
const pocketIDAssertionType = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

// pocketIDAssertionLife is how long an assertion stands: one token request,
// within Pocket ID's 30 seconds of leeway.
const pocketIDAssertionLife = time.Minute

// pocketIDManagerKey signs the manager's assertions.
type pocketIDManagerKey interface {
	// public is the key as an operator registers it: its JWK, its id and
	// what holds it.
	public(ctx context.Context) (pocketIDPublicKey, error)
	// assertion is one client assertion of the manager to Pocket ID: HQ,
	// by its address (origin), is its issuer, since Pocket ID trusts a
	// federated credential's issuer by its URL, and the manager its
	// subject; Pocket ID is its audience, and its jti unique, which the
	// credential's replay protection holds Pocket ID to.
	assertion(ctx context.Context, now time.Time) (string, error)
}

type pocketIDPublicKey struct {
	jwk         json.RawMessage
	kid, heldBy string
}

// pocketIDClaims are what every assertion of one client names.
type pocketIDClaims struct{ origin, manager, issuer string }

// pocketIDManagerKeyOf is the manager's key for claims, as the host chose
// what holds it. In a file, where there is none yet, generate makes and keeps
// one, and a plan leaves it absent (nil); the TPM's is made only on the
// host, by `hq-host sign --provision controller`.
func (r *Registry) pocketIDManagerKeyOf(claims pocketIDClaims, generate bool) (pocketIDManagerKey, error) {
	if claims.origin == "" {
		return nil, &ProviderError{Message: "HQ names no address of its own, which its manager client's assertion names as issuer"}
	}
	switch socket, inTPM := strings.CutPrefix(r.Env.ClientKey, "tpm:"); {
	case r.Env.ClientKey == "file":
		key, err := r.pocketIDKey(claims.issuer, claims.manager, generate)
		if err != nil || key == nil {
			return nil, err
		}
		return pocketIDFileKey{key: key, claims: claims}, nil
	case inTPM && filepath.IsAbs(socket):
		return pocketIDSigner{socket: socket, claims: claims}, nil
	}
	return nil, &ProviderError{Message: fmt.Sprintf("the controller was told %q holds HQ's manager key: it is `file`, or `tpm:` and the signer's socket", r.Env.ClientKey)}
}

// pocketIDFileKey is a key this controller keeps in its own state.
type pocketIDFileKey struct {
	key    *mldsa.PrivateKey
	claims pocketIDClaims
}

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

// pocketIDHeldInFile is what a page says holds a key file's key.
const pocketIDHeldInFile = "A key file in the controller's state"

// public is the JWK Pocket ID pins, with its id: the RFC 7638 thumbprint, and
// alg, which Pocket ID's verifier needs on an ML-DSA key (jwx v4
// jws/mldsa.go).
func (f pocketIDFileKey) public(context.Context) (pocketIDPublicKey, error) {
	public := jose.JSONWebKey{Key: f.key.PublicKey(), Algorithm: string(jose.MLDSA65), Use: "sig"}
	thumbprint, err := public.Thumbprint(crypto.SHA256)
	if err != nil {
		return pocketIDPublicKey{}, err
	}
	public.KeyID = base64.RawURLEncoding.EncodeToString(thumbprint)
	encoded, err := public.MarshalJSON()
	return pocketIDPublicKey{jwk: encoded, kid: public.KeyID, heldBy: pocketIDHeldInFile}, err
}

func (f pocketIDFileKey) assertion(ctx context.Context, now time.Time) (string, error) {
	public, err := f.public(ctx)
	if err != nil {
		return "", err
	}
	signer, err := jose.NewSigner(jose.SigningKey{Algorithm: jose.MLDSA65, Key: f.key}, (&jose.SignerOptions{}).WithType("JWT").WithHeader("kid", public.kid))
	if err != nil {
		return "", err
	}
	return jwt.Signed(signer).Claims(jwt.Claims{
		Issuer:   f.claims.origin,
		Subject:  f.claims.manager,
		Audience: jwt.Audience{f.claims.issuer},
		IssuedAt: jwt.NewNumericDate(now),
		Expiry:   jwt.NewNumericDate(now.Add(pocketIDAssertionLife)),
		ID:       rand.Text(),
	}).Serialize()
}

// pocketIDSigner is the host's TPM, through root's `hq-host sign --serve
// controller` on socket: it mints each assertion whole from the host's
// configuration, so the controller never holds the key and checks only that
// what it signs for is what HQ declared.
type pocketIDSigner struct {
	socket string
	claims pocketIDClaims
}

// pocketIDSignerBound is the longest a request to the signer takes: it loads
// the key and signs once.
const pocketIDSignerBound = 10 * time.Second

// pocketIDSignerAnswer is the signer's answer (package sign's Answer).
type pocketIDSignerAnswer struct {
	Assertion string          `json:"assertion"`
	Issuer    string          `json:"issuer"`
	Subject   string          `json:"subject"`
	Audience  string          `json:"audience"`
	Key       json.RawMessage `json:"key"`
	HeldBy    string          `json:"held_by"`
	Refused   string          `json:"refused"`
	Command   string          `json:"command"`
}

// errPocketIDSigner is the host's signer giving no key or assertion, and the
// command on the host that fixes it.
type errPocketIDSigner struct{ said, command string }

func (e *errPocketIDSigner) Error() string { return e.said }

func (s pocketIDSigner) ask(ctx context.Context, request string) (pocketIDSignerAnswer, error) {
	ctx, cancel := context.WithTimeout(ctx, pocketIDSignerBound)
	defer cancel()
	conn, err := new(net.Dialer).DialContext(ctx, "unix", s.socket)
	if err != nil {
		return pocketIDSignerAnswer{}, &errPocketIDSigner{
			said:    fmt.Sprintf("HQ could not reach the host's TPM signer at %s: %v", s.socket, err),
			command: "systemctl status severino-hq-sign-controller.socket",
		}
	}
	defer conn.Close()
	if deadline, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(deadline)
	}
	var answer pocketIDSignerAnswer
	if _, err = io.WriteString(conn, request+"\n"); err == nil {
		err = json.NewDecoder(bufio.NewReader(io.LimitReader(conn, 1<<16))).Decode(&answer)
	}
	switch {
	case err != nil:
		return answer, &errPocketIDSigner{said: "the host's TPM signer gave no answer: " + err.Error(), command: "journalctl -u 'severino-hq-sign-controller@*'"}
	case answer.Refused != "":
		return answer, &errPocketIDSigner{said: "the host's TPM signer refused: " + answer.Refused, command: answer.Command}
	}
	return answer, nil
}

// signsFor refuses a signer whose issuer, subject or audience is not what
// HQ declared, naming both.
func (s pocketIDSigner) signsFor(issuer, subject string, audience []string) error {
	for _, each := range []struct{ name, signed, declared string }{
		{"issuer", issuer, s.claims.origin}, {"subject", subject, s.claims.manager}, {"audience", strings.Join(audience, " "), s.claims.issuer},
	} {
		if each.signed != each.declared {
			return &errPocketIDSigner{
				said:    fmt.Sprintf("the host's TPM signer signs with %s %s, and HQ declares %s", each.name, each.signed, each.declared),
				command: "set signer in /etc/severino-hq/host.json to HQ's",
			}
		}
	}
	return nil
}

func (s pocketIDSigner) public(ctx context.Context) (pocketIDPublicKey, error) {
	answer, err := s.ask(ctx, "registration")
	if err != nil {
		return pocketIDPublicKey{}, err
	}
	if err := s.signsFor(answer.Issuer, answer.Subject, []string{answer.Audience}); err != nil {
		return pocketIDPublicKey{}, err
	}
	var public jose.JSONWebKey
	if err := public.UnmarshalJSON(answer.Key); err != nil || !public.IsPublic() {
		return pocketIDPublicKey{}, &errPocketIDSigner{said: "the host's TPM signer's key is no public JWK"}
	}
	return pocketIDPublicKey{jwk: answer.Key, kid: public.KeyID, heldBy: answer.HeldBy}, nil
}

func (s pocketIDSigner) assertion(ctx context.Context, _ time.Time) (string, error) {
	answer, err := s.ask(ctx, "assertion")
	if err != nil {
		return "", err
	}
	token, err := jwt.ParseSigned(answer.Assertion, []jose.SignatureAlgorithm{jose.ES256, jose.ES384, jose.ES512})
	var claims jwt.Claims
	if err == nil {
		err = token.UnsafeClaimsWithoutVerification(&claims)
	}
	if err != nil {
		return "", &errPocketIDSigner{said: "the host's TPM signer answered with no assertion"}
	}
	if err := s.signsFor(claims.Issuer, claims.Subject, claims.Audience); err != nil {
		return "", err
	}
	return answer.Assertion, nil
}
