package providers

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Each declared Caddy host is asked, and where no connection says its role,
// every SSH host is.
func TestCaddyHostsAsked(t *testing.T) {
	for _, test := range []struct {
		roles map[string]string
		asked []string
	}{
		{map[string]string{"edge": "caddy", "mirror": "caddy", "box": "backup"}, []string{"ssh edge routes", "ssh mirror routes"}},
		{map[string]string{"edge": "", "box": ""}, []string{"ssh box routes", "ssh edge routes"}},
	} {
		e := newEstate(t)
		held := []connections.Connection{}
		for ref, role := range test.roles {
			e.answers["ssh "+ref+" routes"] = []byte(`{"apps":{}}`)
			held = append(held, sshConnection(ref, connections.SSHTransport{Host: "192.0.2.9", User: "hq", Port: "22", HostKey: "ssh-ed25519 AAAA", Role: role}))
		}
		e.held = supplied(held...)
		e.read(runtime.ResourceKindCaddyRoute)
		if !slices.Equal(slices.Sorted(slices.Values(e.requests())), test.asked) {
			t.Errorf("roles %v: asked %v", test.roles, e.requests())
		}
	}
}

// The server the controller runs on is read for its routes as any other is,
// and never for what root reads of it or only another machine can say.
func TestTheControllersOwnMachineIsReadOnce(t *testing.T) {
	e := newEstate(t)
	e.held = supplied(append(e.held.All(), sshConnection("here", connections.SSHTransport{Host: "192.0.2.10", User: "hq", Port: "22", HostKey: "ssh-ed25519 AAAA", Role: caddyRole}))...)
	c := e.controller()
	c.Addresses = func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.ParseIP("192.0.2.10"), Mask: net.CIDRMask(24, 32)}}, nil
	}
	if refs := c.elsewhere(t.Context()); !slices.Equal(refs, []string{"edge"}) {
		t.Errorf("asked for its restart and its open ports: %v", refs)
	}
	if refs := c.Supplied.RoleRefs(caddyRole); !slices.Equal(refs, []string{"edge", "here"}) {
		t.Errorf("asked for its routes: %v", refs)
	}
}

// certificatesRead is each route of the server whose Caddy answers config, its
// certificates read by dialer.
func certificatesRead(t *testing.T, config string, dialer peers) map[string]runtime.CaddyRouteRecord {
	t.Helper()
	c := newEstate(t, replies{"ssh edge routes": []byte(config)}).controller()
	c.TLS = dialer
	routes, err := c.caddyRoutes(t.Context())
	read := map[string]runtime.CaddyRouteRecord{}
	for _, route := range must(routes, err) {
		read[route.Domain] = route
	}
	return read
}

// A route's certificate is the one its server shows for its name, one no
// delivery would accept included, and a route with none says why.
func TestCaddyRouteCertificates(t *testing.T) {
	soon, ended := time.Now().AddDate(0, 0, 30), time.Now().AddDate(0, 0, -1)
	pair := func(until time.Time, name string) *tls.Certificate {
		chain, key := issuedUntil(until, name)
		return new(must(tls.X509KeyPair([]byte(chain), []byte(key))))
	}
	held := map[string]*tls.Certificate{"app.example.com": pair(soon, "app.example.com"), "ended.example.com": pair(ended, "ended.example.com"), "other.example.com": pair(soon, "app.example.com")}
	server := httptest.NewUnstartedServer(nil)
	server.Config.ErrorLog = log.New(io.Discard, "", 0)
	// example.com, which it holds nothing for, is shown httptest's own
	// certificate, by an authority not trusted here.
	server.TLS = &tls.Config{GetCertificate: func(hello *tls.ClientHelloInfo) (*tls.Certificate, error) {
		if hello.ServerName == "none.example.com" {
			return nil, errors.New("no certificate")
		}
		return held[hello.ServerName], nil
	}}
	server.StartTLS()
	defer server.Close()
	root, _ := testRoot()
	roots := x509.NewCertPool()
	roots.AddCert(root)
	dialer := peers(func(ctx context.Context, domain string, question question) TLSPeer {
		return NetTLSDialer{Roots: roots}.peerAt(ctx, domain, server.Listener.Addr().String(), question)
	})

	read := certificatesRead(t, `{"apps":{"http":{"servers":{
		"plain":{"listen":[":80"],"routes":[{"match":[{"host":["plain.example.com","app.example.com"]}]}]},
		"secure":{"listen":[":443"],"routes":[{"match":[{"host":["app.example.com","ended.example.com","example.com","other.example.com","none.example.com","*.example.org"]}]}]}}}}}`, dialer)
	const untrusted = "certificate not trusted for this name"
	for domain, want := range map[string]struct{ issuer, expires, unread, delivery string }{
		"app.example.com":   {"Example CA", stamp(soon), "", ""},
		"ended.example.com": {"Example CA", stamp(ended), "", untrusted},
		"example.com":       {"Acme Co", stamp(server.Certificate().NotAfter), "", untrusted},
		"other.example.com": {"", "", caddyAnothersName, untrusted},
		"none.example.com":  {"", "", "the server refused TLS for this name", "the server refused TLS for this name"},
		"plain.example.com": {"", "", caddyWithoutTLS, untrusted},
		"*.example.org":     {"", "", caddyWildcard, untrusted},
	} {
		route, shown, refused := read[domain], runtime.ProxyCertificate{}, ""
		if route.Certificate != nil {
			shown = *route.Certificate
		}
		if err := dialer(t.Context(), domain, nil).err; err != nil {
			refused = err.Error()
		}
		if shown.Provider != want.issuer || shown.ExpiresOn != want.expires || route.CertificateUnread != want.unread || refused != want.delivery {
			t.Errorf("%s: %+v, %q, for a delivery %q", domain, shown, route.CertificateUnread, refused)
		}
	}
}

// A site is asked one request over the connection its certificate is read by,
// none where that certificate is refused, and one that only refuses HQ is not
// called down.
func TestCaddySitesAnswer(t *testing.T) {
	proxied := func(status int) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Via", "1.1 Caddy")
			w.Header().Set("Location", "https://sign-in.example.com/")
			w.WriteHeader(status)
		}
	}
	own := func(status int) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(status) }
	}
	closes := func(http.ResponseWriter, *http.Request) { panic(http.ErrAbortHandler) }
	hangs := func(_ http.ResponseWriter, request *http.Request) { <-request.Context().Done() }
	const app, gated, none = `[{"handler":"reverse_proxy","upstreams":[{"dial":"127.0.0.1:1"}]}]`,
		`[{"handler":"subroute","routes":[{"match":[{"not":[{"remote_ip":{"ranges":["192.0.2.0/24"]}}]}],"handle":[{"handler":"static_response","abort":true}]},{"handle":[{"handler":"reverse_proxy","upstreams":[{"dial":"127.0.0.1:1"}]}]}]}]`,
		`[{"handler":"static_response"}]`
	yes, no := new(true), new(false)
	sites := map[string]struct {
		handle string
		serve  http.HandlerFunc
		want   *bool
	}{
		"up":        {app, proxied(http.StatusOK), yes},
		"sign-in":   {app, proxied(http.StatusFound), yes},
		"not-found": {app, proxied(http.StatusNotFound), yes},
		"static":    {none, own(http.StatusNotFound), yes},
		"gone":      {app, own(http.StatusBadGateway), no},
		"broken":    {none, own(http.StatusServiceUnavailable), no},
		"in-place":  {app, own(http.StatusForbidden), nil},
		"closes":    {app, closes, no},
		"gated":     {gated, closes, nil},
		"hangs":     {app, hangs, no},
		"asks-who":  {app, own(http.StatusOK), nil},
		"expired":   {app, proxied(http.StatusOK), nil},
	}
	routes := []string{}
	for name, site := range sites {
		routes = append(routes, fmt.Sprintf(`{"match":[{"host":["%s.example.com"]}],"handle":%s}`, name, site.handle))
	}
	var mu sync.Mutex
	asked := map[string]int{}
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, request *http.Request) {
		mu.Lock()
		asked[request.Host+" "+request.RemoteAddr]++
		mu.Unlock()
		sites[strings.TrimSuffix(request.Host, ".example.com")].serve(w, request)
	}))
	server.Config.ErrorLog = log.New(io.Discard, "", 0)
	certificate := func(until time.Time) tls.Certificate {
		chain, key := issuedUntil(until, "*.example.com")
		return must(tls.X509KeyPair([]byte(chain), []byte(key)))
	}
	valid, expired := certificate(time.Now().AddDate(0, 0, 30)), certificate(time.Now().AddDate(0, 0, -1))
	server.TLS = &tls.Config{GetConfigForClient: func(hello *tls.ClientHelloInfo) (*tls.Config, error) {
		config := &tls.Config{Certificates: []tls.Certificate{valid}}
		if hello.ServerName == "expired.example.com" {
			config.Certificates[0] = expired
		}
		if hello.ServerName == "asks-who.example.com" {
			config.ClientAuth = tls.RequireAnyClientCert
		}
		return config, nil
	}}
	server.StartTLS()
	defer server.Close()
	root, _ := testRoot()
	roots := x509.NewCertPool()
	roots.AddCert(root)

	read := certificatesRead(t, `{"apps":{"http":{"servers":{"srv0":{"listen":[":443"],"routes":[`+strings.Join(routes, ",")+`]}}}}}`, func(ctx context.Context, domain string, question question) TLSPeer {
		if domain == "hangs.example.com" {
			var stop context.CancelFunc
			ctx, stop = context.WithTimeout(ctx, time.Second)
			defer stop()
		}
		return NetTLSDialer{Roots: roots}.peerAt(ctx, domain, server.Listener.Addr().String(), question)
	})
	said := func(answers *bool) string {
		if answers == nil {
			return "not known"
		}
		return strconv.FormatBool(*answers)
	}
	for name, site := range sites {
		route := read[name+".example.com"]
		if said(route.Answers) != said(site.want) || route.Certificate == nil {
			t.Errorf("%s: answers %s, not %s, its certificate %v", name, said(route.Answers), said(site.want), route.Certificate)
		}
	}
	// Neither the expired one nor the one that asks who its client is gets a request.
	if len(asked) != len(sites)-2 || slices.Max(slices.Collect(maps.Values(asked))) != 1 {
		t.Errorf("asked %v", asked)
	}
}

// A server that stopped answering costs one timeout, however many names it has.
func TestAStoppedServerIsWaitedForOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		start := time.Now()
		read := certificatesRead(t, `{"apps":{"http":{"servers":{"srv0":{"routes":[{"match":[{"host":["a.example.com","b.example.com"]}]}]}}}}}`, func(context.Context, string, question) TLSPeer {
			time.Sleep(tlsDialTimeout)
			return TLSPeer{err: dialFailure(context.DeadlineExceeded)}
		})
		if waited := time.Since(start); waited != tlsDialTimeout || read["a.example.com"].CertificateUnread != "timed out" || read["b.example.com"].CertificateUnread != "timed out" {
			t.Errorf("%+v took %s", read, waited)
		}
	})
}
