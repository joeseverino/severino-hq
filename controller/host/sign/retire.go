package sign

import (
	"crypto"
	"crypto/mldsa"
	"crypto/x509"
	"encoding/base64"
	"encoding/pem"
	"fmt"
	"io"
	"os"

	jose "github.com/go-jose/go-jose/v4"
)

// retire removes each file that held client's key before the TPM did
// (Former), as root before the command gives root up, and says the id of the
// key each held, which the operator removes from that client's credential at
// the identity provider: so once the TPM holds a key, neither a copy of the
// disk nor the provider holds one of HQ's that signs.
func (s *Signer) retire(client Client, out io.Writer) error {
	paths, err := s.Former(client)
	if err != nil {
		return fmt.Errorf("the files that held HQ's %s key before the TPM cannot be found: %w", client, err)
	}
	for _, path := range paths {
		kid, err := kidOf(path)
		if err != nil {
			return fmt.Errorf("%s held HQ's %s key before the TPM, and is no key this host can name (%w): remove it by hand once its key is off the provider", path, client, err)
		}
		if err := os.Remove(path); err != nil {
			return err
		}
		fmt.Fprintf(out, "Removed %s, which held the key %s: remove that key from HQ's %s client at the identity provider.\n", path, kid, client)
	}
	return nil
}

// kidOf is the RFC 7638 thumbprint the key in path is registered by: a PEM
// private key, as HQ's web keeps it, or an ML-DSA-65 seed, as the
// controller does.
func kidOf(path string) (string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	var public crypto.PublicKey
	if block, _ := pem.Decode(data); block != nil {
		key, err := x509.ParsePKCS8PrivateKey(block.Bytes)
		if err != nil {
			return "", err
		}
		signer, ok := key.(crypto.Signer)
		if !ok {
			return "", fmt.Errorf("a %T signs nothing", key)
		}
		public = signer.Public()
	} else {
		key, err := mldsa.NewPrivateKey(mldsa.MLDSA65(), data)
		if err != nil {
			return "", err
		}
		public = key.PublicKey()
	}
	thumbprint, err := (&jose.JSONWebKey{Key: public}).Thumbprint(crypto.SHA256)
	if err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(thumbprint), nil
}
