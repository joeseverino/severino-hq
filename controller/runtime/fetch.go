package runtime

import (
	"cmp"
	"context"
	"errors"
	"net"
	"net/http"
	"syscall"

	"github.com/joeseverino/severino-hq/controller/internal/bounded"
)

// Document is one document read whole from an https address outside the estate.
type Document struct {
	// Name is what a refusal calls it ("the feed"), and Over the refusal of one larger than Limit bytes.
	Name, Over string
	Address    string
	Headers    map[string]string
	Limit      int
	// Redirects is how many it may take, each to an https address.
	Redirects int
	// Dial refuses an address about to be connected to, asked after its name
	// resolved and again at each redirect (net.Dialer's Control). Nil admits any.
	Dial func(network, address string, _ syscall.RawConn) error
}

// Fetch is the document's bytes. No error carries its address, which may hold a token.
func (h *HTTPClient) Fetch(ctx context.Context, document Document) ([]byte, error) {
	request, err := directRequest(ctx, http.MethodGet, document.Address, document.Headers, nil)
	if err != nil || request.URL.Scheme != "https" {
		return nil, &ProviderError{Message: document.Name + "'s address is not an https address", Failure: FailureClassAddress}
	}
	client := &http.Client{Transport: h.Transport, Timeout: cmp.Or(h.Timeout, DefaultRequestTimeout), CheckRedirect: func(next *http.Request, via []*http.Request) error {
		if len(via) > document.Redirects || next.URL.Scheme != "https" {
			return &ProviderError{Message: document.Name + " redirected to an address that is not https, or too often", Failure: FailureClassAddress}
		}
		// It would tell the next host this address, token and all.
		next.Header.Del("Referer")
		return nil
	}}
	if document.Dial != nil {
		// Connections of its own: one kept from another request was never put
		// to the rule, and through a proxy the rule would judge the proxy.
		transport := trusting(h.roots)
		transport.Proxy = nil
		transport.DialContext = (&net.Dialer{Timeout: client.Timeout, Control: document.Dial}).DialContext
		defer transport.CloseIdleConnections()
		client.Transport = repeating{transport}
	}
	response, err := client.Do(request)
	if err != nil {
		if provider, ok := errors.AsType[*ProviderError](err); ok {
			return nil, provider
		}
		if timedOut(err) {
			return nil, &ProviderError{Message: document.Name + " did not answer in time", Failure: FailureClassNetwork}
		}
		return nil, &ProviderError{Message: document.Name + " could not be reached", Failure: FailureClassNetwork}
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, RefusedAnswer(response)
	}
	data, err := bounded.Read(response.Body, document.Limit, &ProviderError{Message: document.Over})
	if larger, ok := errors.AsType[*ProviderError](err); ok {
		return nil, larger
	}
	if err != nil {
		return nil, &ProviderError{Message: document.Name + " could not be read", Failure: FailureClassNetwork}
	}
	return data, nil
}
