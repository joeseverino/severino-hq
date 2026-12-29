package providers

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/internal/atomicdir"
	"github.com/joeseverino/severino-hq/controller/internal/atomicfile"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

var certificateEnd = []byte("-----END CERTIFICATE-----")

// splitChain is the leaf with its end marker, and the rest of the chain.
func splitChain(fullchain []byte) ([]byte, []byte, error) {
	leaf, chain, found := bytes.Cut(fullchain, certificateEnd)
	if !found {
		return nil, nil, &ProviderError{Message: "certificate chain does not contain a leaf certificate"}
	}
	out := append(append(append([]byte{}, leaf...), certificateEnd...), '\n')
	return out, bytes.TrimLeft(chain, " \t\n\r\x0b\x0c"), nil
}

// readBundle reads a snapshot bundle: exactly the two files, nothing else.
func readBundle(payload []byte) ([]byte, []byte, error) {
	fullchain, privateKey, err := edge.ReadBundle(payload)
	if err != nil {
		return nil, nil, &ProviderError{Message: err.Error()}
	}
	return fullchain, privateKey, nil
}

// validateCertificate checks the chain's leaf against its key and the names it
// must cover, and returns the leaf's SHA-256 fingerprint.
func validateCertificate(fullchain, privateKey []byte, domains []string) (string, error) {
	leaf, err := edge.Pair(fullchain, privateKey)
	switch {
	case errors.Is(err, edge.ErrCertificateUnreadable):
		return "", &ProviderError{Message: "certificate unreadable", Err: err}
	case errors.Is(err, edge.ErrKeyUnreadable):
		return "", &ProviderError{Message: "private key unreadable", Err: err}
	case err != nil:
		return "", &ProviderError{Message: err.Error()}
	}
	digest := sha256.Sum256(leaf.Raw)
	sans := nameSet(leaf.DNSNames)
	missing := []string{}
	for _, domain := range sortedKeys(nameSet(domains)) {
		if !sans[domain] {
			missing = append(missing, domain)
		}
	}
	if len(missing) > 0 {
		return "", &ProviderError{Message: "issued certificate is missing names: " + strings.Join(missing, ", ")}
	}
	return hex.EncodeToString(digest[:]), nil
}

func (r *Registry) acmeDir() (string, error) {
	if r.Env.ACMEDir == "" {
		return "", &ProviderError{Err: runtime.ErrSettingMissing}
	}
	return r.Env.ACMEDir, nil
}

// certificateName and certificateDomain are the contract's patterns, which
// HQ's tls.certificate declaration takes its name pattern from, checked again
// where they reach an order, a challenge record name and a path.
var (
	certificateName       = api.MustPattern("TLSCertificateName")
	certificateNameLength = api.MustLimit("TLSCertificateName", "maxLength")
	certificateDomain     = api.MustPattern("TLSCertificateDomain")
)

// lineagePath is where this certificate's lineage is kept, for a name that is
// one: certificate/<name>, beside the account keys.
func (r *Registry) lineagePath(spec runtime.TLSCertificateSpec) (string, error) {
	if len([]rune(spec.CertificateName)) > certificateNameLength || !certificateName.MatchString(spec.CertificateName) {
		return "", &ProviderError{Message: "the certificate name is not a name HQ can keep a certificate under"}
	}
	acme, err := r.acmeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(acme, "certificate", spec.CertificateName), nil
}

// checkedDomains is the names an order asks for, each a domain name.
func checkedDomains(spec runtime.TLSCertificateSpec) ([]string, error) {
	for _, domain := range spec.Domains {
		if !certificateDomain.MatchString(domain) {
			return nil, &ProviderError{Message: "a certificate domain is not a domain name"}
		}
	}
	return spec.Domains, nil
}

func readLineage(dir string) ([]byte, []byte, error) {
	fullchain, err := os.ReadFile(filepath.Join(dir, "fullchain.pem"))
	if err != nil {
		return nil, nil, err
	}
	privateKey, err := os.ReadFile(filepath.Join(dir, "privkey.pem"))
	if err != nil {
		return nil, nil, err
	}
	return fullchain, privateKey, nil
}

// lineage is the certificate last saved for this spec.
func (r *Registry) lineage(spec runtime.TLSCertificateSpec) ([]byte, []byte, error) {
	dir, err := r.lineagePath(spec)
	if err != nil {
		return nil, nil, err
	}
	fullchain, privateKey, err := readLineage(dir)
	if err != nil {
		return nil, nil, &ProviderError{Message: "the saved certificate is unavailable to apply again"}
	}
	return fullchain, privateKey, nil
}

// lineageMaterial reads the lineage only when called, so an unchanged pass never opens the key.
func (r *Registry) lineageMaterial(spec runtime.TLSCertificateSpec) func() ([]byte, []byte, error) {
	return func() ([]byte, []byte, error) {
		dir, err := r.lineagePath(spec)
		if err != nil {
			return nil, nil, err
		}
		return readLineage(dir)
	}
}

// resumableLineage is a saved certificate that some consumer does not hold yet
// and that is not itself due, instead of issuing again: what a
// failed renewal left, or what a consumer added since has still to be given.
// Nil where there is none, or where it no longer covers the spec's names.
func (r *Registry) resumableLineage(ctx context.Context, spec runtime.TLSCertificateSpec, held *runtime.CertificateRenewal, placed []placement) (*heldPair, error) {
	dir, err := r.lineagePath(spec)
	if err != nil {
		return nil, err
	}
	fullchain, privateKey, err := readLineage(dir)
	if err != nil {
		return nil, nil
	}
	fingerprint, err := validateCertificate(fullchain, privateKey, spec.Domains)
	if err != nil || !slices.ContainsFunc(placed, func(at placement) bool { return at.holds != fingerprint }) {
		return nil, nil
	}
	leaf, err := edge.FirstCertificate(fullchain)
	if err != nil {
		return nil, &ProviderError{Message: "the saved certificate is unreadable", Err: err}
	}
	if due, err := time.Parse(time.RFC3339, r.renewal(ctx, leaf, held).Due); err != nil || !r.Now().Before(due) {
		return nil, nil
	}
	return &heldPair{fullchain, privateKey}, nil
}

// saveLineage puts a certificate where readLineage finds it: the two files
// are written to a directory beside the lineage, then the two directories
// trade names in one step, so a reader sees the old pair or the new one.
func saveLineage(dir string, fullchain, privateKey []byte) error {
	parent := filepath.Dir(dir)
	if err := os.MkdirAll(parent, 0o700); err != nil {
		return err
	}
	// What an interrupted save left beside the lineage is never read.
	if leftovers, err := filepath.Glob(filepath.Join(parent, "."+filepath.Base(dir)+".*")); err == nil {
		for _, leftover := range leftovers {
			_ = os.RemoveAll(leftover)
		}
	}
	staged, err := os.MkdirTemp(parent, "."+filepath.Base(dir)+".")
	if err != nil {
		return err
	}
	defer os.RemoveAll(staged)
	for _, file := range []struct {
		name string
		data []byte
		mode os.FileMode
	}{{"fullchain.pem", fullchain, 0o644}, {"privkey.pem", privateKey, 0o600}} {
		if err := atomicfile.WriteNew(filepath.Join(staged, file.name), file.data, file.mode); err != nil {
			return err
		}
	}
	if err := atomicfile.SyncDir(staged); err != nil {
		return err
	}
	if err := atomicdir.Replace(staged, dir); err != nil {
		return err
	}
	return atomicfile.SyncDir(parent)
}

// issueCertificate orders the certificate over DNS-01 and saves it as the
// spec's lineage. Nothing is saved unless the whole order succeeded and the
// certificate covers the spec's names with the key beside it; the challenge
// records are removed either way, after the save.
func (r *Registry) issueCertificate(ctx context.Context, spec runtime.TLSCertificateSpec) (*heldPair, error) {
	lineage, err := r.lineagePath(spec)
	if err != nil {
		return nil, err
	}
	domains, err := checkedDomains(spec)
	if err != nil {
		return nil, err
	}
	acme, err := r.acmeDir()
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(acme)
	if err != nil || !info.IsDir() || syscall.Access(acme, 2) != nil {
		return nil, &ProviderError{Message: "ACME state directory is not writable"}
	}
	challenges := r.challenges()
	ctx, cancel := context.WithTimeout(ctx, acmeOrderTimeout)
	defer cancel()
	result, err := r.orderCertificate(ctx, acme, challenges, domains, savedLeaf(lineage))
	if err == nil {
		err = saveIssued(lineage, result, domains)
	}
	if cleanup := challenges.finish(ctx); cleanup != nil {
		err = errors.Join(err, cleanup)
	}
	if err != nil {
		return nil, err
	}
	return &heldPair{result.fullchain, result.privateKey}, nil
}

// saveIssued checks an issued certificate against the spec, then saves it.
func saveIssued(lineage string, result issued, domains []string) error {
	if _, err := validateCertificate(result.fullchain, result.privateKey, domains); err != nil {
		return err
	}
	if err := saveLineage(lineage, result.fullchain, result.privateKey); err != nil {
		return &ProviderError{Message: "the issued certificate could not be saved", Err: err}
	}
	return nil
}
