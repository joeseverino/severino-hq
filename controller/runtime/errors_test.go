package runtime

import (
	"errors"
	"fmt"
	"net/http"
	"testing"
	"time"
)

// What a provider's answer means is read from its status, and its own words
// are only ever the detail: a service that failed is never said to refuse.
func TestAnAnswerIsWordedByItsStatus(t *testing.T) {
	for _, c := range []struct {
		status         int
		failure        FailureClass
		said           string
		reason, detail string
	}{
		{500, "", "internal error; reference = example", "Example failed to answer the list", "HTTP 500: internal error; reference = example"},
		{503, "", "", "Example failed to answer the list", "HTTP 503"},
		{0, "", "Internal error in D1 DB storage caused object to be reset.", "Example failed to answer the list", "Internal error in D1 DB storage caused object to be reset."},
		{0, "", "no such column", "Example refused the list: it needs a scope", "no such column"},
		{429, "", "slow down", "Example asked HQ to slow down", "HTTP 429: slow down"},
		{401, FailureClassCredential, "", "Example refused HQ's credential: it needs a scope", "HTTP 401"},
		{403, FailureClassPermission, "no", "Example refused the list: it needs a scope", "HTTP 403: no"},
		{404, "", "", "Example refused the list: it needs a scope", "HTTP 404"},
	} {
		err := fmt.Errorf("zone: %w", (&ProviderError{HTTPStatus: c.status, Failure: c.failure}).Of("Example", "the list", "it needs a scope", c.said))
		failure, _ := Classify(err)
		if reason, detail := Said(err); reason != "zone: "+c.reason || detail != c.detail || failure != c.failure {
			t.Errorf("%d: got %q, %q, %q", c.status, reason, detail, failure)
		}
	}
}

// A wait a provider asks for is read as a moment in both forms its header
// takes, and is there through whatever wraps the refusal.
func TestARefusalKeepsTheMomentItsHeaderNames(t *testing.T) {
	now := time.Date(2030, 1, 2, 3, 4, 5, 0, time.UTC)
	for asked, want := range map[string]time.Time{
		"":                              {},
		"soon":                          {},
		"90":                            now.Add(90 * time.Second),
		"Wed, 02 Jan 2030 04:00:00 GMT": time.Date(2030, 1, 2, 4, 0, 0, 0, time.UTC),
	} {
		if at := RetryAfter(http.Header{"Retry-After": {asked}}, now); !at.Equal(want) {
			t.Errorf("%q: got %v, want %v", asked, at, want)
		}
	}
	refused := RefusedAnswer(&http.Response{StatusCode: http.StatusTooManyRequests, Header: http.Header{"Retry-After": {"90"}}})
	if at := RetryAt(fmt.Errorf("list zones: %w", refused)); at.IsZero() {
		t.Error("the moment was lost in the wrapping")
	}
}

// A report carries HQ's words apart from the cause's own text, whatever
// context wraps them; an error with no cause named apart is all reason.
func TestSaidKeepsTheCauseApartFromTheReason(t *testing.T) {
	cause := errors.New("json: cannot unmarshal string into Go value of type int")
	cases := []struct {
		err            error
		reason, detail string
	}{
		{errors.New("boom"), "boom", ""},
		{&ProviderError{Message: "provider unreachable"}, "provider unreachable", ""},
		{&ProviderError{Err: cause}, cause.Error(), ""},
		{fmt.Errorf("zone example.com: %w", &ProviderError{Message: "read rows", Err: cause}), "zone example.com: read rows", cause.Error()},
		{&ProviderError{Message: "connection example", Err: ErrNoSuchConnection}, "connection example: not supplied to the controller", ""},
	}
	for _, c := range cases {
		if reason, detail := Said(c.err); reason != c.reason || detail != c.detail {
			t.Errorf("%v: got %q %q", c.err, reason, detail)
		}
	}
}
