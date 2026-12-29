package providers

import (
	"context"
	"crypto/x509"
	"log/slog"
	"time"

	"github.com/go-acme/lego/v5/certificate"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// When a certificate is due is decided here, for every certificate HQ issues:
// by its authority (ACME Renewal Information, RFC 9773), else by its own life.

// The wait between two asks of the authority: what it says in Retry-After,
// held between a minute and a day, and six hours where it says nothing or
// gives no answer (RFC 9773 4.3).
const (
	renewalAskSoonest = time.Minute
	renewalAskDefault = 6 * time.Hour
	renewalAskLatest  = 24 * time.Hour
)

// shortLife is a life below which a certificate is due halfway through it,
// where a longer one is due with a third of it left, as Let's Encrypt advises.
const shortLife = 10 * 24 * time.Hour

// shareOfLife is when a certificate no authority speaks for is due.
func shareOfLife(leaf *x509.Certificate) time.Time {
	life := leaf.NotAfter.Sub(leaf.NotBefore)
	if life < shortLife {
		return leaf.NotAfter.Add(-life / 2)
	}
	return leaf.NotAfter.Add(-life / 3)
}

// renewal is when the certificate leaf is of is due. held is what was last
// decided: of this certificate, it stands until the authority may be asked
// again, and past that where the authority does not answer.
func (r *Registry) renewal(ctx context.Context, leaf *x509.Certificate, held *runtime.CertificateRenewal) *runtime.CertificateRenewal {
	fingerprint, now := readingOf("", leaf).FingerprintSha256, r.Now().UTC()
	due, chosen := shareOfLife(leaf), time.Time{}
	if held != nil && held.FingerprintSha256 == fingerprint {
		if again, err := time.Parse(time.RFC3339, held.AskAgain); err == nil && now.Before(again) {
			return held
		}
		if at, err := time.Parse(time.RFC3339, held.Due); err == nil {
			due, chosen = at, at
		}
	}
	wait := renewalAskDefault
	// An expired certificate is never asked about (RFC 9773 4.3).
	if now.Before(leaf.NotAfter) {
		if info, err := r.renewalInfo(ctx, leaf); err != nil {
			slog.Info("the certificate authority gave no renewal window", "error", err)
		} else {
			due = dueWithin(info, chosen, now)
			if info.RetryAfter > 0 {
				wait = min(max(info.RetryAfter, renewalAskSoonest), renewalAskLatest)
			}
		}
	}
	return &runtime.CertificateRenewal{FingerprintSha256: fingerprint, Due: stamp(due), AskAgain: stamp(now.Add(wait))}
}

// dueWithin is the moment of the authority's window a certificate renews at:
// the one chosen before while the window still holds it, else one lego picks
// at random (RFC 9773 4.2). A window that has passed was due by its end.
func dueWithin(info *certificate.RenewalInfo, chosen, now time.Time) time.Time {
	start, end := info.SuggestedWindow.Start, info.SuggestedWindow.End
	if !end.After(now) {
		return end
	}
	if !chosen.Before(start) && !chosen.After(end) {
		return chosen
	}
	return *info.ShouldRenewAt(now, end.Sub(now))
}

// renewalInfo asks the certificate authority for one certificate's window.
func (r *Registry) renewalInfo(ctx context.Context, leaf *x509.Certificate) (*certificate.RenewalInfo, error) {
	acme, err := r.acmeDir()
	if err != nil {
		return nil, err
	}
	client, err := r.acmeAuthority(acme)
	if err != nil {
		return nil, err
	}
	return client.Certificate.GetRenewalInfo(ctx, leaf)
}

// savedLeaf is the leaf of the certificate saved in a lineage, nil where none
// can be read.
func savedLeaf(lineage string) *x509.Certificate {
	fullchain, _, err := readLineage(lineage)
	if err != nil {
		return nil
	}
	leaf, err := edge.FirstCertificate(fullchain)
	if err != nil {
		return nil
	}
	return leaf
}

// sayRenewal puts in an action's report when the certificate it left saved is due.
func (r *Registry) sayRenewal(ctx context.Context, spec runtime.TLSCertificateSpec, held *runtime.CertificateRenewal, result Result) {
	status, ok := result.Status.(*runtime.TLSCertificateStatus)
	dir, err := r.lineagePath(spec)
	if !ok || err != nil {
		return
	}
	status.Renewal = held
	if leaf := savedLeaf(dir); leaf != nil {
		status.Renewal = r.renewal(ctx, leaf, held)
	}
}
