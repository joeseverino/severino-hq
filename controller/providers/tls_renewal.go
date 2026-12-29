package providers

import (
	"context"
	"crypto/x509"
	"errors"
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
	if at := info.ShouldRenewAt(now, end.Sub(now)); at != nil {
		return *at
	}
	return end // Further off than a duration counts.
}

// renewalInfo asks the certificate authority for one certificate's window,
// which ends no later than the certificate does. One that starts once the
// certificate has expired is no answer.
func (r *Registry) renewalInfo(ctx context.Context, leaf *x509.Certificate) (*certificate.RenewalInfo, error) {
	acme, err := r.acmeDir()
	if err != nil {
		return nil, err
	}
	client, err := r.acmeAuthority(acme)
	if err != nil {
		return nil, err
	}
	info, err := client.Certificate.GetRenewalInfo(ctx, leaf)
	if err != nil {
		return nil, err
	}
	window := &info.SuggestedWindow
	if !window.Start.Before(leaf.NotAfter) {
		return nil, errors.New("the window it named starts after the certificate expires")
	}
	if window.End.After(leaf.NotAfter) {
		window.End = leaf.NotAfter
	}
	return info, nil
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

// sayRenewal has the action's report say when the certificate it left saved is
// due. One whose files are gone is due when last decided, else by the share of
// its life its last reading tells, so it is ordered again before it expires.
func (r *Registry) sayRenewal(ctx context.Context, spec runtime.TLSCertificateSpec, seen runtime.TLSCertificateStatus) {
	held := runtime.RenewalFrom(ctx)
	if dir, err := r.lineagePath(spec); err == nil {
		if leaf := savedLeaf(dir); leaf != nil {
			runtime.RenewalDue(ctx, r.renewal(ctx, leaf, held))
			return
		}
	}
	from, err := time.Parse(time.RFC3339, seen.NotBefore)
	until, unread := time.Parse(time.RFC3339, seen.NotAfter)
	if held == nil && err == nil && unread == nil {
		due := shareOfLife(&x509.Certificate{NotBefore: from, NotAfter: until})
		runtime.RenewalDue(ctx, &runtime.CertificateRenewal{Due: stamp(due), AskAgain: stamp(r.Now())})
	}
}
