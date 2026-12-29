package providers

import (
	"encoding/hex"
	"encoding/json"
	"testing"
	"testing/synctest"
	"time"

	"github.com/letsencrypt/pebble/v2/core"

	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A certificate is due when its authority says, asked no more often than it
// allows; a window it moves early is followed, and an answer it does not give
// changes nothing. A renewal's order names the certificate it replaces.
func TestARenewalIsDueWhenItsAuthoritySays(t *testing.T) {
	f := newIssuance(t, "due.example.com")
	synctest.Test(t, func(t *testing.T) {
		if err := f.order(t); err != nil {
			t.Fatal(err)
		}
		leaf := savedLeaf(must(f.c.lineagePath(f.spec)))
		now := leaf.NotBefore.Add(24 * time.Hour)
		f.c.Now = func() time.Time { return now }
		answers := func(answer string) {
			if err := authority.store.SetARIResponse(leaf.SerialNumber, answer); err != nil {
				t.Fatal(err)
			}
		}
		window := func(from, to time.Time) string {
			return string(must(json.Marshal(core.RenewalInfo{SuggestedWindow: core.SuggestedWindow{Start: from, End: to}})))
		}

		first := f.c.renewal(t.Context(), leaf, nil)
		offered := core.RenewalInfoSimple(leaf.NotBefore, leaf.NotAfter).SuggestedWindow
		if due := must(time.Parse(time.RFC3339, first.Due)); due.Before(offered.Start.Add(-time.Second)) || due.After(offered.End) {
			t.Errorf("due %s, outside %+v", first.Due, offered)
		}

		answers(window(now.Add(-2*time.Hour), now.Add(-time.Hour)))
		now = now.Add(5 * time.Hour)
		if held := f.c.renewal(t.Context(), leaf, first); *held != *first {
			t.Errorf("asked again before Retry-After: %+v", held)
		}
		now = now.Add(2 * time.Hour)
		revoked := f.c.renewal(t.Context(), leaf, first)
		if due := must(time.Parse(time.RFC3339, revoked.Due)); due.After(now) {
			t.Errorf("a window that has passed is due %s", revoked.Due)
		}

		now = now.Add(7 * time.Hour)
		for _, answer := range []string{"not a window", "{}", window(now.Add(2*time.Hour), now.Add(time.Hour)), window(leaf.NotAfter, leaf.NotAfter.Add(time.Hour)), window(now.AddDate(400, 0, 0), now.AddDate(401, 0, 0))} {
			answers(answer)
			if kept := f.c.renewal(t.Context(), leaf, first); kept.Due != first.Due {
				t.Errorf("%s moved %s to %s", answer, first.Due, kept.Due)
			}
			if alone := f.c.renewal(t.Context(), leaf, nil); alone.Due != stamp(shareOfLife(leaf)) {
				t.Errorf("%s named no window, and it is due %s", answer, alone.Due)
			}
		}

		answers(window(leaf.NotAfter.Add(-time.Second), now.AddDate(400, 0, 0)))
		if last := f.c.renewal(t.Context(), leaf, nil); last.Due > stamp(leaf.NotAfter) {
			t.Errorf("due %s, after it expires", last.Due)
		}

		if err := f.order(t); err != nil {
			t.Fatal(err)
		}
		synctest.Wait() // The authority marks it after it answers.
		replaced := must(authority.store.GetOrderByIssuedSerial(hex.EncodeToString(leaf.SerialNumber.Bytes())))
		replaced.RLock()
		defer replaced.RUnlock()
		if !replaced.IsReplaced {
			t.Error("the order did not name the certificate it replaces")
		}
	})
}

// A certificate no authority speaks for is due with a third of its life left,
// or half where that life is short.
func TestAShareOfItsLifeDecidesWhereNoAuthorityDoes(t *testing.T) {
	chain, _ := issuedUntil(estateNow, "app.example.com")
	leaf := must(edge.FirstCertificate([]byte(chain)))
	for life, left := range map[int]int{90: 30, 45: 15, 6: 3} {
		leaf.NotBefore = leaf.NotAfter.AddDate(0, 0, -life)
		if due := shareOfLife(leaf); !due.Equal(leaf.NotAfter.AddDate(0, 0, -left)) {
			t.Errorf("%d days: due %s before it expires", life, leaf.NotAfter.Sub(due))
		}
		// One whose saved files are gone still says so, by what was last read of it.
		f, said := newIssuance(t, "app.example.com"), ""
		_, err := f.c.issued(f.c.reconcileTLS)(runtime.WithRenewal(t.Context(), func(due *runtime.CertificateRenewal) { said = due.Due }),
			f.spec, runtime.TLSCertificateStatus{NotBefore: stamp(leaf.NotBefore), NotAfter: stamp(leaf.NotAfter)})
		if err == nil || said != stamp(leaf.NotAfter.AddDate(0, 0, -left)) {
			t.Errorf("%d days, its files gone: due %q, %v", life, said, err)
		}
	}
}
