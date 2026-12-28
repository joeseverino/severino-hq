package runtime

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptrace"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
)

// OnlyReads marks a request that only reads whatever its method (a query sent
// as a POST), so a failed answer to it is asked for once more. It is net/http's
// own mark: an Idempotency-Key with no value, which is never sent.
const OnlyReads = "Idempotency-Key"

const (
	repeatWait = time.Second
	// repeatHolds is how much of an answer is held until it has arrived, so
	// one cut off within it is asked for again.
	repeatHolds = 4 << 20
)

// repeating asks once more for a read the provider failed: it answered 500,
// 502, 503 or 504, or dropped the connection before its answer was whole. A
// write, a refusal, a limit, a timeout, an address nothing answers at, and a
// wait the provider asks for that is longer than repeatWait are never asked
// again. Both tries are within the one deadline the request came with.
type repeating struct{ http.RoundTripper }

func (t repeating) RoundTrip(request *http.Request) (*http.Response, error) {
	_, reads := request.Header[OnlyReads]
	if !reads && request.Method != http.MethodGet && request.Method != http.MethodHead {
		return t.RoundTripper.RoundTrip(request)
	}
	response, failed, err := t.ask(request)
	if !failed || !waited(request.Context()) {
		return response, err
	}
	if response != nil {
		_ = response.Body.Close()
	}
	if request.GetBody != nil {
		request = request.Clone(request.Context())
		if request.Body, err = request.GetBody(); err != nil {
			return nil, err
		}
	}
	response, _, err = t.ask(request)
	return response, err
}

// ask is one try, and whether the provider failed it.
func (t repeating) ask(request *http.Request) (*http.Response, bool, error) {
	connected := false
	ctx := httptrace.WithClientTrace(request.Context(), &httptrace.ClientTrace{GotConn: func(httptrace.GotConnInfo) { connected = true }})
	response, err := t.RoundTripper.RoundTrip(request.WithContext(ctx))
	if err != nil {
		return nil, connected && !timedOut(err), err
	}
	switch response.StatusCode {
	case http.StatusInternalServerError, http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout:
		now := time.Now()
		return response, !RetryAfter(response.Header, now).After(now.Add(repeatWait)), nil
	case http.StatusOK:
		held, err := io.ReadAll(io.LimitReader(response.Body, repeatHolds))
		response.Body = struct {
			io.Reader
			io.Closer
		}{io.MultiReader(bytes.NewReader(held), response.Body), response.Body}
		return response, err != nil && !timedOut(err), nil
	}
	return response, false, nil
}

// waited is whether the wait passed with time left to ask again.
func waited(ctx context.Context) bool {
	if deadline, ok := ctx.Deadline(); ok && time.Until(deadline) <= repeatWait {
		return false
	}
	return clock.Sleep(ctx, repeatWait) == nil
}
