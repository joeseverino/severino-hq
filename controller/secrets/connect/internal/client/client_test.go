package client

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/secrets/connecttest"
)

// anyPort admits the port of a test's in-process server.
func anyPort(int) error { return nil }

func token(t *testing.T) Token {
	t.Helper()
	found, err := NewToken([]byte(connecttest.Token + "\n"))
	if err != nil {
		t.Fatal(err)
	}
	return found
}

func client(t *testing.T, fake *connecttest.Fake) *Client {
	t.Helper()
	found, err := New(fake.Server.URL, token(t), anyPort)
	if err != nil {
		t.Fatal(err)
	}
	found.Sleep = func(context.Context, time.Duration) error { return nil }
	return found
}

// The endpoint is explicit IPv4 loopback, and, outside a test, a port only
// root can listen on, since the loopback rule proves the address and not who
// answers there. The dialer holds the same rule on the address it is about to
// reach, whatever the endpoint said.
func TestOnlyRootsConnectOnLoopbackIsEverDialed(t *testing.T) {
	for _, endpoint := range []string{
		"", "https://127.0.0.1:80", "http://localhost:80", "http://[::1]:80", "http://127.0.0.1",
		"http://127.0.0.1:80/", "http://127.0.0.1:80/v1", "http://127.0.0.1:0", "http://127.0.0.1:65536",
		"http://127.0.0.1:999999", "http://192.0.2.10:80", "http://127.0.0.2:80", "http://user@127.0.0.1:80",
		"https://example.com", "http://127.0.0.1:80@example.com", " http://127.0.0.1:80", "http://127.0.0.1:80\n",
	} {
		if _, err := New(endpoint, token(t), anyPort); !errors.Is(err, ErrEndpoint) {
			t.Errorf("endpoint %q was accepted: %v", endpoint, err)
		}
	}
	for port, want := range map[string]error{"1": nil, "443": nil, "1023": nil, "1024": ErrPort, "8080": ErrPort, "65535": ErrPort} {
		if _, err := New("http://127.0.0.1:"+port, token(t), Privileged); !errors.Is(err, want) {
			t.Errorf("a client for port %s: %v", port, err)
		}
		if err := requireLoopback("127.0.0.1:"+port, Privileged); !errors.Is(err, want) {
			t.Errorf("the dialer at port %s: %v", port, err)
		}
	}
	for address, want := range map[string]error{
		"192.0.2.1:80": ErrNotLoopback, "[::1]:8080": ErrNotLoopback, "localhost:8080": ErrNotLoopback, "example.com:80": ErrNotLoopback,
		"0.0.0.0:80": ErrNotLoopback, "10.0.0.1:80": ErrNotLoopback, "[::ffff:127.0.0.1]:80": ErrNotLoopback, "127.0.0.1": ErrNotLoopback,
		"127.0.0.1:x": ErrNotLoopback, "": ErrNotLoopback, "127.0.0.1:8080": nil, "127.0.0.53:1": nil,
	} {
		if err := requireLoopback(address, anyPort); !errors.Is(err, want) {
			t.Errorf("the dialer at %q: %v", address, err)
		}
	}
	// A client whose endpoint was never checked reaches no listener, and
	// readiness does not retry an address it may not dial.
	fake := connecttest.New(t)
	once := func(context.Context, time.Duration) error { return errors.New("retried") }
	for _, c := range []struct {
		endpoint string
		ports    Ports
		want     error
	}{
		{fake.Server.URL, Privileged, ErrPort}, {"http://192.0.2.1:80", anyPort, ErrNotLoopback},
		{"http://[::1]:80", anyPort, ErrNotLoopback}, {"http://localhost:80", anyPort, ErrNotLoopback},
	} {
		rigged := &Client{endpoint: c.endpoint, authorize: bearer(token(t)), http: newHTTPClient(c.ports), Sleep: once}
		if _, attempts, err := rigged.WaitReady(t.Context()); !errors.Is(err, c.want) || attempts != 1 {
			t.Errorf("%s was dialed %d times: %v", c.endpoint, attempts, err)
		}
	}
	if len(fake.Requests()) != 0 {
		t.Fatalf("the listener on a high port was reached: %v", fake.Requests())
	}
}

func TestTokenIsValidated(t *testing.T) {
	if _, err := New("http://127.0.0.1:80", Token{}, Privileged); err == nil {
		t.Error("an empty token was accepted")
	}
	for _, raw := range []string{"", "\n", "has space", "tab\there", "line\nbreak", "quote'", "semi;colon", "naïve"} {
		if _, err := NewToken([]byte(raw)); err == nil {
			t.Errorf("token %q was accepted", raw)
		} else if raw != "" && strings.TrimSpace(raw) != "" && strings.Contains(err.Error(), raw) {
			t.Errorf("the refusal quotes the token: %v", err)
		}
	}
}

func TestAClientNeverFormatsItsToken(t *testing.T) {
	fake := connecttest.New(t)
	held := client(t, fake)
	var log bytes.Buffer
	slog.New(slog.NewTextHandler(&log, nil)).Info("client", "pointer", held, "value", *held, "wrapped", fmt.Errorf("with %v", held))
	slog.New(slog.NewJSONHandler(&log, nil)).Info("client", "pointer", held, "value", *held, "nested", struct{ C *Client }{held})
	rendered := log.String() + fmt.Sprintf("%v %+v %#v %s %q %x", held, held, held, held, held, held) +
		fmt.Sprintf("%v %+v %#v", *held, *held, *held) + fmt.Sprint(held, *held, []*Client{held}, struct{ C Client }{*held})
	if strings.Contains(rendered, connecttest.Token) {
		t.Fatalf("the token was rendered: %s", rendered)
	}
	if !strings.Contains(rendered, "connect.Client(http://127.0.0.1:") {
		t.Fatalf("a client does not say what it is: %s", rendered)
	}
}

func TestProxyEnvironmentIsIgnored(t *testing.T) {
	proxied := false
	proxy := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { proxied = true }))
	defer proxy.Close()
	for _, name := range []string{"HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY"} {
		t.Setenv(name, proxy.URL)
	}
	t.Setenv("NO_PROXY", "")
	fake := connecttest.New(t)
	if _, err := client(t, fake).Vaults(context.Background()); err != nil {
		t.Fatal(err)
	}
	if proxied {
		t.Fatal("the request went through the environment's proxy")
	}
	if transport := newHTTPClient(anyPort).Transport.(*http.Transport); transport.Proxy != nil {
		t.Fatal("the transport has a proxy function")
	}
}

func TestTheTokenTravelsOnlyInTheAuthorizationHeader(t *testing.T) {
	fake := connecttest.New(t)
	var seen []*http.Request
	fake.Intercept(func(_ http.ResponseWriter, r *http.Request) bool {
		seen = append(seen, r.Clone(context.Background()))
		return false
	})
	c := client(t, fake)
	if _, err := c.Vaults(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Health(context.Background()); err != nil {
		t.Fatal(err)
	}
	for _, request := range seen {
		if strings.Contains(request.URL.String(), connecttest.Token) {
			t.Fatal("the token is in a URL")
		}
		for name, values := range request.Header {
			if name != "Authorization" && strings.Contains(strings.Join(values, " "), connecttest.Token) {
				t.Fatalf("the token is in header %s", name)
			}
		}
		if request.URL.Path == "/health" && request.Header.Get("Authorization") != "" {
			t.Fatal("the unauthenticated health read carried the token")
		}
	}
	if seen[0].Header.Get("Authorization") != "Bearer "+connecttest.Token {
		t.Fatal("the listing did not carry the bearer token")
	}
}

// answers is an answer to every request: its status, type and body.
func answers(status int, contentType, body string) func(http.ResponseWriter, *http.Request) bool {
	return func(w http.ResponseWriter, _ *http.Request) bool {
		w.Header()["Content-Type"] = nil
		if contentType != "" {
			w.Header().Set("Content-Type", contentType)
		}
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
		return true
	}
}

// Every answer that is not the documented one, whole, bounded and of what was
// asked, is refused in its class, with neither the URL nor the token in the
// error; a redirect is one, and is never followed.
func TestAnAnswerThatIsNotWhatWasAskedIsRefused(t *testing.T) {
	const json, other = "application/json", "wwwwwwwwwwwwwwwwwwwwwwwwww"
	vault, one, two := connecttest.VaultID, connecttest.ID(1), connecttest.ID(2)
	item := func(id, vault, extra string) string {
		return `{"id":"` + id + `","category":"LOGIN","vault":{"id":"` + vault + `"}` + extra + `}`
	}
	many := make([]string, MaxItems+1)
	for n := range many {
		many[n] = item(connecttest.ID(n), vault, "")
	}
	elsewhere := false
	target := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { elsewhere = true }))
	defer target.Close()
	redirect := func(status int) func(http.ResponseWriter, *http.Request) bool {
		return func(w http.ResponseWriter, r *http.Request) bool {
			http.Redirect(w, r, target.URL+r.URL.Path, status)
			return true
		}
	}
	items := func(c *Client) error { _, err := c.Items(t.Context(), vault); return err }
	oneItem := func(c *Client) error { _, err := c.Item(t.Context(), vault, one); return err }
	oneVault := func(c *Client) error { _, err := c.Vault(t.Context(), vault); return err }
	for name, c := range map[string]struct {
		answer func(http.ResponseWriter, *http.Request) bool
		ask    func(*Client) error
		class  error
		says   string
	}{
		"oversized":                {answers(200, json, `["`+strings.Repeat("a", MaxResponseBytes)+`"]`), items, ErrResponse, "larger than the response bound"},
		"more items than a vault":  {answers(200, json, `[`+strings.Join(many, ",")+`]`), items, ErrResponse, "more items"},
		"malformed":                {answers(200, json, `[{"id":`), items, ErrResponse, ""},
		"wrong content type":       {answers(200, "text/html", `[]`), items, ErrResponse, "not JSON"},
		"no content type":          {answers(200, "", `[]`), items, ErrResponse, "not JSON"},
		"trailing data":            {answers(200, json, `[] []`), items, ErrResponse, ""},
		"wrong shape":              {answers(200, json, `{"items":[]}`), items, ErrResponse, ""},
		"repeated member":          {answers(200, json, `[`+item(one, vault, `,"id":"`+two+`"`)+`]`), items, ErrResponse, "documented shape"},
		"item listed twice":        {answers(200, json, `[`+item(one, vault, "")+`,`+item(one, vault, "")+`]`), items, ErrResponse, "listed twice"},
		"malformed identifier":     {answers(200, json, `[`+item("../../v1/vaults", vault, "")+`]`), items, ErrResponse, "no valid identifier"},
		"missing identifier":       {answers(200, json, `[{"category":"LOGIN","vault":{"id":"`+vault+`"}}]`), items, ErrResponse, "no valid identifier"},
		"another vault's item":     {answers(200, json, `[`+item(one, other, "")+`]`), items, ErrResponse, "another vault"},
		"invalid utf-8":            {answers(200, json, "[{\"id\":\"\xff\"}]"), items, ErrResponse, ""},
		"client error":             {answers(http.StatusTeapot, json, `[]`), items, ErrResponse, "HTTP 418"},
		"no content":               {answers(http.StatusNoContent, "", ""), items, ErrResponse, "HTTP 204"},
		"moved for good":           {redirect(http.StatusMovedPermanently), items, ErrRedirect, ""},
		"moved":                    {redirect(http.StatusFound), items, ErrRedirect, ""},
		"moved, method kept":       {redirect(http.StatusTemporaryRedirect), items, ErrRedirect, ""},
		"a substituted item":       {answers(200, json, item(two, vault, "")), oneItem, ErrResponse, "another item"},
		"the item elsewhere":       {answers(200, json, item(one, other, "")), oneItem, ErrResponse, "another item"},
		"a substituted vault":      {answers(200, json, `{"id":"`+other+`","name":"Another Vault","contentVersion":1}`), oneVault, ErrResponse, "another vault"},
		"a vault of no identifier": {answers(200, json, `{"name":"No identifier","contentVersion":1}`), oneVault, ErrResponse, "another vault"},
	} {
		t.Run(name, func(t *testing.T) {
			fake := connecttest.New(t)
			fake.Intercept(c.answer)
			err := c.ask(client(t, fake))
			if !errors.Is(err, c.class) || !strings.Contains(err.Error(), c.says) {
				t.Fatalf("accepted or misclassified: %v", err)
			}
			if strings.Contains(err.Error(), "127.0.0.1") || strings.Contains(err.Error(), connecttest.Token) {
				t.Fatalf("the error carries the URL or the token: %v", err)
			}
		})
	}
	if elsewhere {
		t.Error("a redirect was followed")
	}
}

// Only an identifier 1Password writes reaches a request's path.
func TestAMalformedIdentifierIsNeverRequested(t *testing.T) {
	fake := connecttest.New(t)
	c, vault, item := client(t, fake), connecttest.VaultID, connecttest.ID(1)
	for _, bad := range []string{"", "../x", "UPPERCASEUPPERCASEUPPERCAS", "short", item + "/files", "example-item"} {
		_, asItem := c.Item(t.Context(), vault, bad)
		_, asItemsVault := c.Item(t.Context(), bad, item)
		_, asListed := c.Items(t.Context(), bad)
		_, asVault := c.Vault(t.Context(), bad)
		for _, err := range []error{asItem, asItemsVault, asListed, asVault} {
			if !errors.Is(err, ErrIdentifier) {
				t.Errorf("id %q reached a path: %v", bad, err)
			}
		}
	}
	if len(fake.Requests()) != 0 {
		t.Fatalf("a malformed identifier was requested: %v", fake.Requests())
	}
}

func TestDenialIsFinalAndUnavailabilityIsRetriedUnderTheDeadline(t *testing.T) {
	fake := connecttest.New(t)
	denied, err := NewToken([]byte("another.token"))
	if err != nil {
		t.Fatal(err)
	}
	c, _ := New(fake.Server.URL, denied, anyPort)
	c.Sleep = func(context.Context, time.Duration) error { return nil }
	if _, attempts, err := c.WaitReady(context.Background()); !errors.Is(err, ErrDenied) || attempts != 1 {
		t.Fatalf("a refused token was retried or accepted: %d %v", attempts, err)
	}

	// Locked after a restart: unavailable until the authenticated request lands.
	fake.Set(func(s *connecttest.State) { s.Unavailable = 3 })
	var waits []time.Duration
	c = client(t, fake)
	c.Sleep = func(_ context.Context, d time.Duration) error { waits = append(waits, d); return nil }
	vaults, attempts, err := c.WaitReady(context.Background())
	if err != nil || attempts != 4 || len(vaults) != 1 {
		t.Fatalf("readiness: %d attempts, %v", attempts, err)
	}
	if len(waits) != 3 || waits[0] != firstBackoff || waits[1] != 2*firstBackoff || waits[2] != 4*firstBackoff {
		t.Fatalf("backoff: %v", waits)
	}
	if fake.Count("/health") != 0 {
		t.Fatal("readiness was read from /health")
	}

	// Never ready: the context's deadline ends it, with the class intact.
	fake.Set(func(s *connecttest.State) { s.Unavailable = 1 << 30 })
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	c = client(t, fake)
	waits = nil
	c.Sleep = func(ctx context.Context, d time.Duration) error {
		if waits = append(waits, d); len(waits) == 8 {
			cancel()
		}
		return ctx.Err()
	}
	if _, _, err := c.WaitReady(ctx); !errors.Is(err, ErrUnavailable) || slices.Max(waits) != maxBackoff {
		t.Fatalf("an unavailable Connect, waited on for %v, was not reported as one: %v", waits, err)
	}
}

// Nothing listens on loopback's port 1, and only root could.
func TestNothingListeningIsUnavailable(t *testing.T) {
	c, err := New("http://127.0.0.1:1", token(t), Privileged)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.Vaults(context.Background()); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("a closed port was not unavailable: %v", err)
	}
}

func TestASlowAnswerIsCutOffByTheContext(t *testing.T) {
	fake := connecttest.New(t)
	release := make(chan struct{})
	fake.Intercept(func(http.ResponseWriter, *http.Request) bool { <-release; return true })
	defer close(release)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	if _, err := client(t, fake).Vaults(ctx); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("a stalled answer was not unavailable: %v", err)
	}
}

func TestHealthReportsSyncState(t *testing.T) {
	fake := connecttest.New(t)
	fake.Set(func(s *connecttest.State) { s.SyncStatus = "TOKEN_NEEDED" })
	health, err := client(t, fake).Health(context.Background())
	if err != nil || health.Version != "1.8.1" || len(health.Dependencies) != 2 || *health.Dependencies[0].Status != "TOKEN_NEEDED" {
		t.Fatalf("health: %+v %v", health, err)
	}
}
