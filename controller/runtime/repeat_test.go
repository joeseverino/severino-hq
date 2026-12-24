package runtime

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptrace"
	"strings"
	"testing"
	"testing/iotest"
	"testing/synctest"
	"time"
)

// try is how one request is answered: a status, the wait it asks for and what
// cuts its body short, or what drops the connection first. The zero one is an
// address nothing answers at.
type try struct {
	status       int
	wait         string
	cut, dropped error
}

// tries answers each request in turn, and keeps one it was not to be asked.
type tries []try

func (t *tries) RoundTrip(request *http.Request) (*http.Response, error) {
	if len(*t) == 0 {
		*t = tries{{}}
		return nil, errors.New("asked again")
	}
	now := (*t)[0]
	*t = (*t)[1:]
	if sent, _ := io.ReadAll(request.Body); string(sent) != "asked" || now == (try{}) {
		return nil, errors.New("connection refused")
	}
	if trace := httptrace.ContextClientTrace(request.Context()); trace != nil {
		trace.GotConn(httptrace.GotConnInfo{})
	}
	body := io.Reader(strings.NewReader("{}"))
	if now.cut != nil {
		body = io.MultiReader(strings.NewReader("{"), iotest.ErrReader(now.cut))
	}
	return &http.Response{StatusCode: now.status, Header: http.Header{"Retry-After": {now.wait}}, Body: io.NopCloser(body)}, now.dropped
}

// A read the provider failed is asked once more, body and all, and is what the
// second try answers. Nothing else is sent twice: a write may have happened,
// and a refusal repeated locks a credential out.
func TestOnlyAReadTheProviderFailedIsAskedOnceMore(t *testing.T) {
	good, failed, late := try{status: 200}, try{status: 503}, context.DeadlineExceeded
	dropped, cut := try{dropped: io.EOF}, try{status: 200, cut: io.ErrUnexpectedEOF}
	for name, tc := range map[string]struct {
		method string
		within time.Duration
		tries  tries // every one is asked, and no more
	}{
		"a read failed":            {"GET", 0, tries{failed, good}},
		"failed twice":             {"GET", 0, tries{failed, failed}},
		"dropped":                  {"GET", 0, tries{dropped, good}},
		"dropped mid-answer":       {"GET", 0, tries{cut, good}},
		"dropped mid-answer twice": {"GET", 0, tries{cut, cut}},
		"a query posted":           {"QUERY", 0, tries{failed, good}},
		"a wait it keeps":          {"GET", 0, tries{{status: 503, wait: "1"}, good}},
		"a longer wait":            {"GET", 0, tries{{status: 503, wait: "30"}}},
		"no time to wait":          {"GET", repeatWait, tries{failed}},
		"a write failed":           {"POST", 0, tries{failed}},
		"a write dropped":          {"PUT", 0, tries{dropped}},
		"a write cut short":        {"DELETE", 0, tries{cut}},
		"a timeout":                {"GET", 0, tries{{dropped: late}}},
		"a timeout mid-answer":     {"GET", 0, tries{{status: 200, cut: late}}},
		"nothing answers":          {"GET", 0, tries{{}}},
		"refused":                  {"GET", 0, tries{{status: 401}}},
		"limited":                  {"GET", 0, tries{{status: 429}}},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				method, headers := tc.method, map[string]string{}
				if method == "QUERY" {
					method, headers[OnlyReads] = "POST", ""
				}
				left := tc.tries
				client := &HTTPClient{Timeout: tc.within, Transport: repeating{&left}}
				_, err := client.Request(t.Context(), "https://provider.example.com", method, headers, "asked")
				if len(left) != 0 || (err == nil) != (tc.tries[len(tc.tries)-1] == good) {
					t.Errorf("not asked, or asked beyond them: %v: %v", left, err)
				}
			})
		})
	}
}
