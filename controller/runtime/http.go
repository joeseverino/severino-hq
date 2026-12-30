package runtime

import (
	"bytes"
	"cmp"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"github.com/joeseverino/severino-hq/controller/internal/mask"
)

const MaxResponseBytes = 32 << 20

// maxRefusalBytes bounds the body kept from a non-2xx answer.
const maxRefusalBytes = 64 << 10

// HTTPClient has a request-local redirect policy. A read may follow only its
// own origin and never forwards caller credentials to the redirected request.
type HTTPClient struct {
	Transport http.RoundTripper
	Timeout   time.Duration
	roots     *x509.CertPool
}

// NewHTTPClient is a client that trusts a server's certificate by roots.
func NewHTTPClient(roots *x509.CertPool) *HTTPClient {
	return &HTTPClient{Transport: repeating{trusting(roots)}, Timeout: DefaultRequestTimeout, roots: roots}
}

func trusting(roots *x509.CertPool) *http.Transport {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.TLSClientConfig = &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: roots}
	return transport
}

// Direct is a client for what speaks HTTP itself (a signed request, a
// library), which leaves a redirect as the answer: what it signed names one
// host. Each request is bounded by timeout.
func (h *HTTPClient) Direct(timeout time.Duration) *http.Client {
	return &http.Client{Transport: h.Transport, Timeout: timeout, CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
}

// learnCredential learns the credential a request header carries: every
// token this process sends a vendor goes through here, minted or held, so the
// mask strikes it whatever reached it first.
func learnCredential(name, value string) {
	canonical := http.CanonicalHeaderKey(name)
	switch {
	case canonical == "Authorization", canonical == "Proxy-Authorization", canonical == "Cookie":
	case strings.Contains(canonical, "Key"), strings.Contains(canonical, "Token"), strings.Contains(canonical, "Secret"):
	default:
		return
	}
	mask.Learn(value)
	// The credential after its scheme: Bearer, Basic, Token.
	if _, credential, ok := strings.Cut(value, " "); ok {
		mask.Learn(credential)
	}
}

func timedOut(err error) bool {
	netErr, ok := errors.AsType[net.Error](err)
	return ok && netErr.Timeout()
}

// requestFailure says why a request got no answer, and what to do where this
// server is what has to change. Of the address only its host is named: the
// rest can carry a token.
func requestFailure(err error) *ProviderError {
	dialed, opening := errors.AsType[*net.OpError](err)
	failed := &ProviderError{Message: "the service is unreachable", Failure: FailureClassNetwork, Unsent: opening && dialed.Op == "dial"}
	host := "the service"
	if asked, ok := errors.AsType[*url.Error](err); ok {
		if address, err := url.Parse(asked.URL); err == nil {
			host = address.Hostname()
		}
	}
	_, unnamed := errors.AsType[*net.DNSError](err)
	_, unknown := errors.AsType[x509.UnknownAuthorityError](err)
	refused, invalid := errors.AsType[*tls.CertificateVerificationError](err)
	switch {
	case unnamed:
		failed.Message = "HQ's server can't find " + host + ": check its DNS there with 'getent hosts " + host + "'"
	case unknown:
		failed.Message = "HQ's server does not trust the certificate of " + host + ": " + hostcore.TrustAuthority
	case invalid:
		failed.Message = "the certificate of " + host + " is not valid: " + strings.TrimPrefix(refused.Err.Error(), "x509: ")
	case timedOut(err):
		failed.Message = "the request timed out"
	}
	return failed
}

func origin(u *url.URL) string {
	port := u.Port()
	if port == "" {
		switch u.Scheme {
		case "https":
			port = "443"
		case "http":
			port = "80"
		}
	}
	return strings.ToLower(u.Scheme) + "://" + strings.ToLower(u.Hostname()) + ":" + port
}

// Answer is what a provider answered: its 2xx status and validated JSON body,
// undecoded, which each provider decodes once into its own type; an empty
// body is nil. Its headers (the ETag of the version read, what a rate limit
// has left) come with any answer, a refusal or a body that fails its checks
// included, and are nil only when nothing answered.
type Answer struct {
	Status int
	Header http.Header
	Body   json.RawMessage
}

// Request is Exchange's body alone.
func (h *HTTPClient) Request(ctx context.Context, address, method string, headers map[string]string, payload any) (json.RawMessage, error) {
	answer, err := h.Exchange(ctx, address, method, headers, payload)
	if err != nil {
		return nil, err
	}
	return answer.Body, nil
}

// directRequest is a request to an address that names its host itself and
// carries no credential, whose headers' credentials are learned.
func directRequest(ctx context.Context, method, address string, headers map[string]string, body []byte) (*http.Request, error) {
	request, err := http.NewRequestWithContext(ctx, method, address, bytes.NewReader(body))
	if err != nil || request.URL.User != nil || request.URL.Hostname() == "" || (request.URL.Scheme != "http" && request.URL.Scheme != "https") {
		return nil, &ProviderError{Message: "not a direct API address", Failure: FailureClassAddress}
	}
	for name, value := range headers {
		if name == OnlyReads {
			request.Header[OnlyReads] = nil
			continue
		}
		request.Header.Set(name, value)
		learnCredential(name, value)
	}
	return request, nil
}

func (h *HTTPClient) Exchange(ctx context.Context, address, method string, headers map[string]string, payload any) (Answer, error) {
	var body []byte
	contentType := "application/json"
	if payload != nil {
		switch p := payload.(type) {
		case url.Values:
			body = []byte(p.Encode())
			contentType = "application/x-www-form-urlencoded"
		case string:
			body = []byte(p)
		case []byte:
			body = p
		default:
			var err error
			body, err = json.Marshal(payload)
			if err != nil {
				return Answer{}, &ProviderError{Message: "the request could not be encoded"}
			}
		}
	}
	request, err := directRequest(ctx, method, address, headers, body)
	if err != nil {
		return Answer{}, err
	}
	if request.Header.Get("Accept") == "" {
		request.Header.Set("Accept", "application/json")
	}
	if payload != nil && request.Header.Get("Content-Type") == "" {
		request.Header.Set("Content-Type", contentType)
	}
	client := &http.Client{Transport: h.Transport, Timeout: cmp.Or(h.Timeout, DefaultRequestTimeout), CheckRedirect: func(next *http.Request, via []*http.Request) error {
		if len(via) >= 10 {
			return &ProviderError{Message: "the service redirected too many times", Failure: FailureClassAddress}
		}
		if method != "GET" && method != "HEAD" {
			return &ProviderError{Message: "the service redirected a write request, which is not followed; use its direct API address", Failure: FailureClassAddress}
		}
		if origin(next.URL) != origin(request.URL) {
			return &ProviderError{Message: "the service redirected outside its API origin; use its direct API address", Failure: FailureClassAddress}
		}
		for name := range next.Header {
			if !strings.EqualFold(name, "Accept") && !strings.EqualFold(name, "Content-Type") {
				next.Header.Del(name)
			}
		}
		return nil
	}}
	response, err := client.Do(request)
	if err != nil {
		if provider, ok := errors.AsType[*ProviderError](err); ok {
			return Answer{}, provider
		}
		return Answer{}, requestFailure(err)
	}
	defer response.Body.Close()
	answer := Answer{Status: response.StatusCode, Header: response.Header}
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		refusal := RefusedAnswer(response)
		refusal.Body, _ = io.ReadAll(io.LimitReader(response.Body, maxRefusalBytes))
		return answer, refusal
	}
	data, err := bounded.Read(response.Body, MaxResponseBytes, &ProviderError{Message: "the service's response was over 32 MB"})
	if larger, ok := errors.AsType[*ProviderError](err); ok {
		return Answer{}, larger
	}
	if err != nil {
		return Answer{}, &ProviderError{Message: "the service's answer could not be read", Failure: FailureClassNetwork}
	}
	if len(data) == 0 {
		return answer, nil
	}
	responseContentType := strings.ToLower(response.Header.Get("Content-Type"))
	if strings.Contains(responseContentType, "text/html") || strings.Contains(responseContentType, "application/xhtml+xml") || bytes.HasPrefix(bytes.TrimSpace(data), []byte("<")) {
		return answer, &ProviderError{Message: "address answered with a web page, not the API; use the service's direct API address", Failure: FailureClassAddress}
	}
	if !json.Valid(data) {
		return answer, &ProviderError{Message: "the service returned invalid JSON"}
	}
	answer.Body = data
	return answer, nil
}

// Download reads what address hands out as a signed link (a job's log): a
// GET of address answered with a redirect, whose target's body read is given,
// cut at limit bytes. The redirect is followed once, to an https address and
// with only the User-Agent of headers, so the credential that asked for the
// link never reaches the host that serves it, and that host redirects
// nowhere: Go's client keeps Authorization on a redirect to a subdomain, and
// every other header on any. The Answer is address's own, its headers what a
// rate limit has left.
func (h *HTTPClient) Download(ctx context.Context, address string, headers map[string]string, limit int64, read func(io.Reader) error) (Answer, error) {
	client := &http.Client{Transport: h.Transport, Timeout: cmp.Or(h.Timeout, DefaultRequestTimeout), CheckRedirect: func(next *http.Request, via []*http.Request) error {
		if len(via) > 1 || next.URL.Scheme != "https" {
			return &ProviderError{Message: "the service's download link is not one https address", Failure: FailureClassAddress}
		}
		for name := range next.Header {
			if !strings.EqualFold(name, "User-Agent") {
				next.Header.Del(name)
			}
		}
		return nil
	}}
	request, err := directRequest(ctx, http.MethodGet, address, headers, nil)
	if err != nil {
		return Answer{}, err
	}
	served, err := client.Do(request)
	// The answer to address: the redirect that handed out the link, or
	// address's own where it handed out none.
	asked := served
	if served != nil && served.Request.Response != nil {
		asked = served.Request.Response
	}
	answer := Answer{}
	if asked != nil {
		answer = Answer{Status: asked.StatusCode, Header: asked.Header}
	}
	if err != nil {
		if provider, ok := errors.AsType[*ProviderError](err); ok {
			return answer, provider
		}
		return answer, requestFailure(err)
	}
	defer served.Body.Close()
	switch {
	case asked == served && served.StatusCode >= 400:
		return answer, RefusedAnswer(served)
	case asked == served:
		return answer, &ProviderError{Message: "the service returned no download link"}
	case served.StatusCode != http.StatusOK:
		return answer, RefusedAnswer(served)
	}
	if err := read(io.LimitReader(served.Body, limit)); err != nil {
		return answer, &ProviderError{Message: "the download could not be read", Failure: FailureClassNetwork, Err: err}
	}
	return answer, nil
}
