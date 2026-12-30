package runtime

import (
	"context"
	"crypto/x509"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
)

// A redirect is followed for a read, on the host asked, without the headers
// the request carried: one to another host is refused, and so is any write's.
func TestOnlyAReadIsRedirectedAndOnlyOnItsOwnHostWithNoCredential(t *testing.T) {
	for _, method := range []string{"GET", "POST", "PUT", "DELETE"} {
		for _, elsewhere := range []bool{false, true} {
			var landed http.Header
			last := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				landed = r.Header.Clone()
				_, _ = w.Write([]byte(`{"ok":true}`))
			})
			other := httptest.NewServer(last)
			to := "/last"
			if elsewhere {
				to = other.URL + to
			}
			routes := http.NewServeMux()
			routes.Handle("/first", http.RedirectHandler(to, http.StatusTemporaryRedirect))
			routes.Handle("/last", last)
			asked := httptest.NewServer(routes)
			_, err := (&HTTPClient{}).Request(t.Context(), asked.URL+"/first", method, map[string]string{"Authorization": "Bearer example", "X-Api-Key": "example"}, nil)
			asked.Close()
			other.Close()
			if method == "GET" && !elsewhere {
				if err != nil || landed == nil || landed.Get("Authorization") != "" || landed.Get("X-Api-Key") != "" {
					t.Errorf("a read redirected on its own host arrived with %v: %v", landed, err)
				}
				continue
			}
			if refused, ok := errors.AsType[*ProviderError](err); landed != nil || !ok || refused.Failure != FailureClassAddress {
				t.Errorf("%s redirected, to another host %t: landed %t, %v", method, elsewhere, landed != nil, err)
			}
		}
	}
}

// An answer is its JSON body whole or a refusal saying why, and both keep the
// headers: the version read, and what a rate limit has left.
func TestAnAnswerIsItsBodyOrARefusal(t *testing.T) {
	for name, tc := range map[string]struct {
		status     int
		body, says string
		failure    FailureClass
	}{
		"read":           {200, `{"read": true}`, "", ""},
		"empty":          {204, "", "", ""},
		"a web page":     {200, "<html>login</html>", "a web page", FailureClassAddress},
		"cut short":      {200, "{", "invalid JSON", ""},
		"over the limit": {200, strings.Repeat("1", MaxResponseBytes+1), "over 32 MB", ""},
		"refused":        {400, `{"errors":[{"message":"must be a valid IPv4 address"}]}`, "refused the request", ""},
	} {
		t.Run(name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("ETag", `"v1"`)
				w.WriteHeader(tc.status)
				_, _ = io.WriteString(w, tc.body)
			}))
			defer server.Close()
			answer, err := (&HTTPClient{}).Exchange(t.Context(), server.URL, "GET", nil, nil)
			if tc.says == "" {
				if err != nil || answer.Status != tc.status || string(answer.Body) != tc.body || answer.Header.Get("ETag") != `"v1"` {
					t.Errorf("%+v %v", answer, err)
				}
				return
			}
			refused, ok := errors.AsType[*ProviderError](err)
			if !ok || refused.Failure != tc.failure || !strings.Contains(err.Error(), tc.says) || len(answer.Body) > 0 {
				t.Fatalf("%+v %v", answer, err)
			}
			if tc.status != 200 && (refused.HTTPStatus != tc.status || string(refused.Body) != tc.body) {
				t.Errorf("the refusal is %+v", refused)
			}
			if len(tc.body) < 1<<10 && answer.Header.Get("ETag") != `"v1"` {
				t.Errorf("the refusal lost its headers: %v", answer.Header)
			}
		})
	}
}

// A request this server cannot make says which of its own faults it is, by the
// host alone.
func TestARequestThisServerCannotMakeSaysWhatIsWrong(t *testing.T) {
	server := httptest.NewUnstartedServer(http.NotFoundHandler())
	server.Config.ErrorLog = log.New(io.Discard, "", 0)
	server.StartTLS()
	defer server.Close()
	trusted := x509.NewCertPool()
	trusted.AddCert(server.Certificate())
	for says, c := range map[string]struct {
		host  string
		roots *x509.CertPool
		dials error
	}{
		"does not trust the certificate of git.example.com: put its CA certificate": {"git.example.com", x509.NewCertPool(), nil},
		"the certificate of git.example.org is not valid":                           {"git.example.org", trusted, nil},
		"can't find git.example.com: check its DNS there":                           {"git.example.com", trusted, &net.OpError{Op: "dial", Err: &net.DNSError{Err: "no such host", Name: "git.example.com", IsNotFound: true}}},
		"the service is unreachable":                                                {"git.example.com", trusted, &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED}},
	} {
		transport := trusting(c.roots)
		transport.DialContext = func(ctx context.Context, network, _ string) (net.Conn, error) {
			if c.dials != nil {
				return nil, c.dials
			}
			return new(net.Dialer).DialContext(ctx, network, server.Listener.Addr().String())
		}
		_, err := (&HTTPClient{Transport: transport}).Exchange(t.Context(), "https://"+c.host+"/api?token=sentinel", "GET", nil, nil)
		if err == nil || !strings.Contains(err.Error(), says) || strings.Contains(err.Error(), "sentinel") {
			t.Errorf("wanted %q, got %v", says, err)
		}
	}
}

// The host serving a download link gets only the User-Agent, even on the
// asking host's own name, where Go's client would send its Authorization,
// and the answer is the asking host's, whose headers say what a rate limit
// has left. A link that is not https is refused before anything is read.
func TestADownloadLinkGetsNoHeaderButTheUserAgent(t *testing.T) {
	var got http.Header
	signed := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got = r.Header.Clone()
		_, _ = w.Write([]byte("log"))
	}))
	defer signed.Close()
	asking := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Ratelimit-Remaining", "41")
		link := signed.URL + "/signed"
		if r.URL.Path == "/plain" {
			link = strings.Replace(link, "https:", "http:", 1)
		}
		http.Redirect(w, r, link, http.StatusFound)
	}))
	defer asking.Close()
	h := &HTTPClient{Transport: signed.Client().Transport}
	var read string
	answer, err := h.Download(t.Context(), asking.URL+"/logs", map[string]string{"Authorization": "Bearer example", "User-Agent": "example-agent", "X-Example": "kept"}, 1<<10, func(body io.Reader) error {
		data, err := io.ReadAll(body)
		read = string(data)
		return err
	})
	if err != nil || read != "log" || answer.Header.Get("X-Ratelimit-Remaining") != "41" {
		t.Fatalf("read %q, answer %+v, err %v", read, answer, err)
	}
	for name := range got {
		if name != "User-Agent" && name != "Accept-Encoding" {
			t.Errorf("the link's host got %s", name)
		}
	}
	_, err = h.Download(t.Context(), asking.URL+"/plain", nil, 1<<10, func(io.Reader) error {
		t.Error("an http link was read")
		return nil
	})
	if provider, ok := errors.AsType[*ProviderError](err); !ok || provider.Failure != FailureClassAddress {
		t.Errorf("an http link: %v", err)
	}
}
