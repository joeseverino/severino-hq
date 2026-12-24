package providers

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/url"
	"strings"

	"github.com/joeseverino/severino-hq/controller/internal/mask"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// vendorDoer is the HttpRequestDoer every generated vendor client sends
// through: it hands each request to the registry's Transport, so egress,
// redirect and budget rules hold for a generated call as for any other.
// Exchange answers only a 2xx and returns any other answer as its error, so
// what the doer returns is a success whose body, when it has one, is JSON
// Exchange already validated.
type vendorDoer struct {
	r *Registry
	// err is why the connection cannot be reached, which every request returns.
	err error
	// headers is the connection's credential, sent with every request.
	headers map[string]string
	// cache scopes the sweep's cache a GET is read once through (cached).
	cache string
	// vendor is what the vendor is called, and said its own words in a
	// refusal's body, a JSON message where it is nil. An exchange that words
	// its own refusals leaves both out.
	vendor string
	said   func([]byte) string
	// exchange is a vendor's own rules around the Transport's, when it has any.
	exchange func(ctx context.Context, url, method string, headers map[string]string, payload any) (runtime.Answer, error)
}

func (d vendorDoer) Do(req *http.Request) (*http.Response, error) {
	if d.err != nil {
		return nil, d.err
	}
	var payload any
	if req.Body != nil {
		body, err := io.ReadAll(req.Body)
		if err != nil {
			return nil, err
		}
		payload = body
	}
	headers := map[string]string{}
	maps.Copy(headers, d.headers)
	for name := range req.Header {
		headers[name] = req.Header.Get(name)
	}
	send := d.exchange
	if send == nil {
		send = d.r.HTTP.Exchange
	}
	exchange := func() (runtime.Answer, error) {
		return send(req.Context(), req.URL.String(), req.Method, headers, payload)
	}
	var answer runtime.Answer
	var err error
	if d.cache != "" && req.Method == http.MethodGet {
		answer, err = cached(req.Context(), d.cache+" "+req.URL.String(), exchange)
	} else {
		answer, err = exchange()
	}
	if refused := refusedBy(err); refused != nil && d.vendor != "" {
		said := d.said
		if said == nil {
			said = messageSaid
		}
		return nil, refused.Of(d.vendor, "the request", "", said(refused.Body))
	}
	if err != nil {
		return nil, err
	}
	header := answer.Header.Clone()
	if header == nil {
		header = http.Header{}
	}
	// An empty body is no JSON, whatever type the vendor says it is.
	header.Del("Content-Type")
	if len(answer.Body) > 0 {
		header.Set("Content-Type", "application/json")
	}
	return &http.Response{StatusCode: answer.Status, Status: http.StatusText(answer.Status), Header: header, Body: io.NopCloser(bytes.NewReader(answer.Body)), Request: req}, nil
}

// refusedBy is the provider's answer behind err, other than a success, for
// the caller to class; nil where it gave none.
func refusedBy(err error) *ProviderError {
	if refused, ok := errors.AsType[*ProviderError](err); ok && refused.HTTPStatus != 0 {
		return new(*refused)
	}
	return nil
}

// httpStatus is the provider's non-2xx status behind err, or 0.
func httpStatus(err error) int {
	if refused := refusedBy(err); refused != nil {
		return refused.HTTPStatus
	}
	return 0
}

// onlyReads marks a generated client's request as one that only reads
// (runtime.OnlyReads).
func onlyReads(_ context.Context, request *http.Request) error {
	request.Header[runtime.OnlyReads] = nil
	return nil
}

// messageSaid is the message a JSON refusal carries, of its own or, as Nginx
// Proxy Manager's, of its error; "" where it carries none.
func messageSaid(body []byte) string {
	var said struct {
		Message string `json:"message"`
		Error   struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	_ = json.Unmarshal(body, &said)
	return strings.TrimSpace(cmp.Or(said.Message, said.Error.Message))
}

// textSaid is a refusal said in plain text.
func textSaid(body []byte) string { return strings.TrimSpace(string(body)) }

// clientCredentials is the token an OAuth client-credentials grant (RFC 6749
// 4.4) is answered at address, asked once a sweep for each client. form is
// what the client sends beside the grant type, needs what a refused client
// takes, and said vendor's own words in a refusal.
func (r *Registry) clientCredentials(ctx context.Context, vendor, client, address, needs string, said func([]byte) string, form func() (url.Values, error)) (string, error) {
	token, err := cached(ctx, vendor+"-token:"+client, func() (string, error) {
		sent, err := form()
		if err != nil {
			return "", err
		}
		sent.Set("grant_type", "client_credentials")
		answer, err := r.HTTP.Request(ctx, address, "POST", nil, sent)
		if refused := refusedBy(err); refused != nil {
			if refused.HTTPStatus < 500 && refused.HTTPStatus != http.StatusTooManyRequests {
				refused.Failure = runtime.FailureClassCredential
			}
			return "", refused.Of(vendor, "the token request", needs, said(refused.Body))
		}
		if err != nil {
			return "", fmt.Errorf("%s token request: %w", vendor, err)
		}
		granted, err := decodeAs[struct {
			AccessToken string `json:"access_token"`
		}](answer, vendor+"'s token answer is unreadable")
		if err != nil {
			return "", err
		}
		if granted.AccessToken == "" {
			return "", &ProviderError{Message: vendor + " returned no access token"}
		}
		return granted.AccessToken, nil
	})
	if err != nil {
		return "", err
	}
	mask.Learn(token)
	return token, nil
}

// vendorReply is any generated client's reply.
type vendorReply interface{ GetBody() []byte }

// replyBody is a generated reply's body, which the generated client has read
// and closed.
func replyBody(reply vendorReply, err error) ([]byte, error) {
	if err != nil {
		return nil, err
	}
	return reply.GetBody(), nil
}

// json200 is a generated reply's 200 body, the zero value for an empty one.
func json200[T any](reply interface{ GetJSON200() *T }, err error) (T, error) {
	if err != nil {
		var zero T
		return zero, err
	}
	return deref(reply.GetJSON200()), nil
}

// json201 is a generated reply's 201 body, the zero value for an empty one.
func json201[T any](reply interface{ GetJSON201() *T }, err error) (T, error) {
	if err != nil {
		var zero T
		return zero, err
	}
	return deref(reply.GetJSON201()), nil
}
