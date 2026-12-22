package providers

import (
	"context"
	"crypto"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/pem"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	legoacme "github.com/go-acme/lego/v5/acme"
	"github.com/go-acme/lego/v5/certificate"
	"github.com/go-acme/lego/v5/challenge/dns01"
	"github.com/go-acme/lego/v5/lego"
	legolog "github.com/go-acme/lego/v5/log"
	"github.com/go-acme/lego/v5/registration"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// DNS-01 issuance through lego, which speaks ACME to the certificate
// authority. HQ supplies the account key, the challenge records and the
// propagation wait. The account key, the lineage and nothing else are kept in
// the ACME state directory; the Cloudflare token is used for the challenge
// records and never written down.

// acmeExchangeTimeout bounds one issuance's talk with the certificate
// authority, from signing in to the saved lineage, apart from the propagation
// wait: an authorization the authority never decides must not hold the pass.
const acmeExchangeTimeout = 10 * time.Minute

// acmeChallengeCleanup bounds removing the challenge records once the order
// has ended, which happens even when the order's own context was cancelled.
const acmeChallengeCleanup = time.Minute

// acmeHTTP is how the controller reaches the certificate authority: the
// controller's trust roots, its request timeout, and no redirect.
func (r *Registry) acmeHTTP() (*http.Client, error) {
	if r.ACMEHTTP != nil {
		return r.ACMEHTTP, nil
	}
	client, err := runtime.NewHTTPClient(r.Env.CAFile)
	if err != nil {
		return nil, err
	}
	return &http.Client{Transport: client.Transport, Timeout: client.Timeout, CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}, nil
}

// propagationDelay is how long a challenge record is given to reach
// Cloudflare's nameservers before the certificate authority is asked to look.
func (r *Registry) propagationDelay() (time.Duration, error) {
	configured := r.Env.ACMEPropagationSeconds
	if configured == "" {
		configured = "30"
	}
	seconds, err := strconv.Atoi(configured)
	if err != nil || seconds < 0 || seconds > 3600 {
		return 0, &ProviderError{Message: "ACME_PROPAGATION_SECONDS is not a number of seconds between 0 and 3600"}
	}
	return time.Duration(seconds) * time.Second, nil
}

// accountKeyPath is where this controller keeps its key for one directory:
// one account per certificate authority, named by a digest of its address so
// no part of the address becomes a path.
func accountKeyPath(acmeDir, directory string) string {
	digest := sha256.Sum256([]byte(directory))
	return filepath.Join(acmeDir, "account", hex.EncodeToString(digest[:8])+".pem")
}

func privateKeyPEM(key crypto.Signer) ([]byte, error) {
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return nil, err
	}
	return pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), nil
}

// accountKey is the key the controller signs to the certificate authority
// with: its own, else a new one, kept in the controller's own place before it
// is used.
func accountKey(acmeDir, directory string) (crypto.Signer, error) {
	path := accountKeyPath(acmeDir, directory)
	if data, err := os.ReadFile(path); err == nil {
		key, err := edge.FirstPrivateKey(data)
		if err != nil {
			return nil, &ProviderError{Message: "the ACME account key is unreadable", Err: err}
		}
		return key, nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, &ProviderError{Message: "the ACME account key could not be read", Err: err}
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	encoded, err := privateKeyPEM(key)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return nil, &ProviderError{Message: "the ACME account key could not be saved", Err: err}
	}
	if err := atomicfile.WriteFile(path, encoded, 0o600); err != nil {
		return nil, &ProviderError{Message: "the ACME account key could not be saved", Err: err}
	}
	return key, nil
}

// acmeAccount is the account lego signs as; lego learns its address from
// the registration.
type acmeAccount struct {
	email string
	key   crypto.Signer
}

func (a acmeAccount) GetEmail() string                           { return a.email }
func (a acmeAccount) GetRegistration() *legoacme.ExtendedAccount { return nil }
func (a acmeAccount) GetPrivateKey() crypto.Signer               { return a.key }

// acmeClient is a client signed in to the account the ACME connection names,
// answering DNS-01 through challenges. Registering an account whose key the
// authority already holds returns that account (RFC 8555 7.3.1), so the terms
// are agreed only the first time the key is seen.
func (r *Registry) acmeClient(ctx context.Context, acmeDir string, challenges *cloudflareChallenges) (*lego.Client, error) {
	// The certificate authority account is the one connection of its shape.
	account, err := runtime.Only(r.Supplied, func(c connections.Connection) *connections.ACME { return c.ACME })
	if err != nil {
		return nil, err
	}
	key, err := accountKey(acmeDir, account.DirectoryURL)
	if err != nil {
		return nil, err
	}
	httpClient, err := r.acmeHTTP()
	if err != nil {
		return nil, err
	}
	// lego writes to stdout unless told otherwise, and stdout is the controller's answer.
	legolog.SetDefault(slog.Default())
	client, err := lego.NewClient(&lego.Config{
		CADirURL: account.DirectoryURL, User: acmeAccount{email: account.Email, key: key},
		UserAgent: "severino-hq-controller", HTTPClient: httpClient,
	})
	if err != nil {
		return nil, &ProviderError{Message: "the certificate authority's directory could not be read", Err: err}
	}
	if _, err := client.Registration.Register(ctx, registration.RegisterOptions{TermsOfServiceAgreed: true}); err != nil {
		return nil, &ProviderError{Message: "the certificate authority refused to register the account", Err: err}
	}
	if err := client.Challenge.SetDNS01Provider(challenges, dns01.WrapPreCheck(challenges.wait)); err != nil {
		return nil, err
	}
	return client, nil
}

// challengeRecord is one TXT record placed for one authorization.
type challengeRecord struct {
	name, zoneID, recordID string
}

// cloudflareChallenges answers DNS-01 through the Cloudflare API connection.
// It finds each zone in the account's own zone list, and gives the records
// one fixed wait, where lego would ask a resolver for both: on a
// split-horizon network the resolver answers for names the public never sees.
type cloudflareChallenges struct {
	r     *Registry
	delay time.Duration
	once  sync.Once
	slept error

	mu      sync.Mutex
	placed  map[string]challengeRecord // by challenge token
	failure []error
}

func (r *Registry) challenges(delay time.Duration) *cloudflareChallenges {
	return &cloudflareChallenges{r: r, delay: delay, placed: map[string]challengeRecord{}}
}

// Present places the record that answers one challenge (RFC 8555 8.4).
func (c *cloudflareChallenges) Present(ctx context.Context, domain, token, keyAuth string) error {
	digest := sha256.Sum256([]byte(keyAuth))
	record, err := c.r.placeChallenge(ctx, "_acme-challenge."+hostname(domain), base64.RawURLEncoding.EncodeToString(digest[:]))
	if err != nil {
		return err
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.placed[token] = record
	return nil
}

// CleanUp removes the record placed for one challenge.
func (c *cloudflareChallenges) CleanUp(ctx context.Context, _, token, _ string) error {
	c.mu.Lock()
	record, ok := c.placed[token]
	delete(c.placed, token)
	c.mu.Unlock()
	if !ok {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), acmeChallengeCleanup)
	defer cancel()
	client := c.r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
	if _, err := cloudflareRead(client.DNSRecordsForAZoneDeleteDNSRecordWithResponse(ctx, record.zoneID, record.recordID)); err != nil {
		err = fmt.Errorf("the challenge record %s could not be removed: %w", record.name, err)
		c.mu.Lock()
		c.failure = append(c.failure, err)
		c.mu.Unlock()
		return err
	}
	return nil
}

// deadline bounds the whole order: the exchange's own budget on top of the
// propagation wait, so no delay propagationDelay accepts is cut short.
func (c *cloudflareChallenges) deadline() time.Duration {
	return c.delay + acmeExchangeTimeout
}

// Timeout is lego's pause before it checks propagation, none here: the
// wait is the one wait gives.
func (c *cloudflareChallenges) Timeout() (time.Duration, time.Duration) {
	return c.deadline(), 0
}

// wait stands in for lego's propagation check. Every record is placed before
// the first check, so the first sleeps the delay and the rest go straight on.
func (c *cloudflareChallenges) wait(ctx context.Context, _, _, _ string, _ dns01.PreCheckFunc) (bool, error) {
	c.once.Do(func() { c.slept = clock.Sleep(ctx, c.delay) })
	return true, c.slept
}

// finish removes any record lego left and reports every removal that
// failed, whether the order succeeded or not.
func (c *cloudflareChallenges) finish(ctx context.Context) error {
	c.mu.Lock()
	tokens := slices.Collect(maps.Keys(c.placed))
	c.mu.Unlock()
	for _, token := range tokens {
		_ = c.CleanUp(ctx, "", token, "")
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	return errors.Join(c.failure...)
}

// challengeZone is the Cloudflare zone a record name falls in: the longest
// zone name it ends with.
func (r *Registry) challengeZone(ctx context.Context, name string) (string, error) {
	zones, err := r.cloudflareZones(ctx, "")
	if err != nil {
		return "", err
	}
	best, bestID := "", ""
	for _, zone := range zones {
		candidate := hostname(zone.Name)
		if candidate != "" && strings.HasSuffix(name, "."+candidate) && len(candidate) > len(best) {
			best, bestID = candidate, zone.ID
		}
	}
	if bestID == "" {
		return "", &ProviderError{Message: fmt.Sprintf("the cloudflare credential cannot see a zone for %q", name)}
	}
	return bestID, nil
}

// placeChallenge creates the TXT record that answers one DNS-01 challenge.
func (r *Registry) placeChallenge(ctx context.Context, name, value string) (challengeRecord, error) {
	zoneID, err := r.challengeZone(ctx, name)
	if err != nil {
		return challengeRecord{}, err
	}
	payload, err := cloudflarePayload(runtime.CloudflareDNSRecordSpec{Name: name, RecordType: "TXT", Content: value, TTL: 60})
	if err != nil {
		return challengeRecord{}, err
	}
	written, err := writtenRecord(cloudflareResult(r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "").DNSRecordsForAZoneCreateDNSRecordWithResponse(ctx, zoneID, payload)))
	if err != nil {
		return challengeRecord{}, err
	}
	if written.ID == "" {
		return challengeRecord{}, &ProviderError{Message: "cloudflare created the challenge record without an id"}
	}
	return challengeRecord{name: name, zoneID: zoneID, recordID: written.ID}, nil
}

// issued is what an order produced: the full chain and the fresh key it
// certifies, as PEM.
type issued struct {
	fullchain, privateKey []byte
}

// orderCertificate runs one order to its certificate. The records it placed
// are removed by the caller's finish, after the result is saved, so a failed
// removal never costs the certificate.
func (r *Registry) orderCertificate(ctx context.Context, acmeDir string, challenges *cloudflareChallenges, domains []string) (issued, error) {
	client, err := r.acmeClient(ctx, acmeDir, challenges)
	if err != nil {
		return issued{}, err
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return issued{}, err
	}
	resource, err := client.Certificate.Obtain(ctx, certificate.ObtainRequest{Domains: domains, PrivateKey: key, Bundle: true})
	if err != nil {
		return issued{}, &ProviderError{Message: "the certificate authority did not issue the certificate", Err: err}
	}
	privateKey, err := privateKeyPEM(key)
	if err != nil {
		return issued{}, err
	}
	return issued{fullchain: resource.Certificate, privateKey: privateKey}, nil
}
