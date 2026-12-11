package sign

import (
	"crypto/ecdsa"
	"crypto/rand"
	"errors"
	"fmt"
	"math/big"

	"github.com/google/go-tpm/tpm2/transport"
)

// Probe is whether this host's TPM still does all the signer needs, proved
// on the TPM itself without making a stored key or changing anything: it
// derives the storage root key, makes a key that is never written, has it
// sign and checks the signature, then loads each provisioned client's key and
// holds it to what template promises, signing no assertion. Each step is one
// journal line with its outcome; the error names the step, or each client,
// that failed and the TPM's code, with the command that fixes a key it no
// longer loads. severino-hq-sign-probe.service runs it at boot and on each
// install, and `hq-host check` reads that unit's last run.
func (s *Signer) Probe() error {
	tpm, err := s.Open()
	if err != nil {
		return s.stepped("open the TPM", "", fmt.Errorf("the TPM could not be opened: %w", err))
	}
	defer tpm.Close()

	_, flush, err := srk(tpm)
	if err == nil {
		flush()
	}
	if err := s.stepped("derive the storage root key", "", err); err != nil {
		return err
	}
	if err := s.stepped("sign with a key that is never stored", "", transient(tpm)); err != nil {
		return err
	}
	var failed []error
	for _, client := range Clients {
		k, err := readKey(s.path(client))
		if errors.Is(err, errNotProvisioned) {
			s.Log.Info("probe", "step", "load the key", "client", client, "outcome", "not provisioned")
			continue
		}
		if err == nil {
			var flush func()
			if _, flush, err = k.loaded(tpm); err == nil {
				flush()
			}
		}
		if err != nil {
			if fix := refusal(client, err).Command; fix != "" {
				err = fmt.Errorf("%w; run `%s`", err, fix)
			}
			err = fmt.Errorf("%s: %w", client, err)
		}
		if err := s.stepped("load the key", client, err); err != nil {
			failed = append(failed, err)
		}
	}
	return errors.Join(failed...)
}

// transient has a key of the suite the signer would choose made, used and
// flushed, its wrapped form dropped.
func transient(tpm transport.TPM) error {
	chosen, err := strongest(tpm)
	if err != nil {
		return err
	}
	k, err := create(tpm, chosen)
	if err != nil {
		return err
	}
	_, public, err := k.suite()
	if err != nil {
		return err
	}
	handle, flush, err := k.loaded(tpm)
	if err != nil {
		return err
	}
	defer flush()
	digest := make([]byte, chosen.sum.Size())
	if _, err := rand.Read(digest); err != nil {
		return err
	}
	width := (public.Curve.Params().BitSize + 7) / 8
	signature, err := signWith(tpm, handle, chosen, width, digest)
	if err != nil {
		return err
	}
	r, sv := new(big.Int).SetBytes(signature[:width]), new(big.Int).SetBytes(signature[width:])
	if !ecdsa.Verify(public, digest, r, sv) {
		return fmt.Errorf("the TPM's %s signature does not verify", chosen.alg)
	}
	return nil
}

// stepped journals one step of the probe, for client when it is one's, and
// passes its error on.
func (s *Signer) stepped(step string, client Client, err error) error {
	attrs := []any{"step", step}
	if client != "" {
		attrs = append(attrs, "client", client)
	}
	if err != nil {
		s.Log.Error("probe", append(attrs, "outcome", "failed", "error", err)...)
		return fmt.Errorf("%s: %w", step, err)
	}
	s.Log.Info("probe", append(attrs, "outcome", "ok")...)
	return nil
}
