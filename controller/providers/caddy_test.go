package providers

import (
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/edge"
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

// caddyLoading is a config that serves each host and loads files from disk.
func caddyLoading(files int, hosts ...string) string {
	loads, routes := []string{}, []string{}
	for i := range files {
		loads = append(loads, fmt.Sprintf(`{"certificate":"/certs/%d/fullchain.pem","key":"/certs/k.pem"}`, i))
	}
	for _, host := range hosts {
		routes = append(routes, `{"match":[{"host":["`+host+`"]}],"handle":[]}`)
	}
	return `{"apps":{"http":{"servers":{"srv0":{"routes":[` + strings.Join(routes, ",") + `]}}},"tls":{"certificates":{"load_files":[` + strings.Join(loads, ",") + `]}}}}`
}

func TestCaddyRouteCertificates(t *testing.T) {
	soon, later := time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC), time.Date(2031, 1, 1, 0, 0, 0, 0, time.UTC)
	leaf := func(until time.Time, name string) string {
		chain, _ := issuedUntil(until, name)
		leaf, _, _ := splitChain([]byte(chain))
		return string(leaf)
	}
	exact, wildcard, wildcardSooner := leaf(soon, "app.example.com"), leaf(later, "*.example.com"), leaf(soon, "*.example.com")
	exits := func(code int) string { return fmt.Sprintf(`{"$status":%d,"$body":"refused"}`, code) }
	for _, test := range []struct {
		name string
		// config is what the edge serves; all and one are what its certificates
		// and certificate operations answer, "-" where the case must not ask.
		config, all, one string
		// expires is when the last route's certificate ends, unread why it has none.
		expires, unread string
	}{
		{"an edge loading no file is not asked", caddyLoading(0, "app.example.com"), "-", "-", "", caddyManagesCertificate},
		{"the host's own name over a wildcard valid longer", caddyLoading(2, "app.example.com"), wildcard + exact, "-", stamp(soon), ""},
		{"of two covering alike, the one valid longest", caddyLoading(2, "api.example.com"), wildcard + wildcardSooner, "-", stamp(later), ""},
		{"a wildcard covers one label only", caddyLoading(1, "a.b.example.com"), wildcard, "-", "", caddyManagesCertificate},
		{"an older target answers certificate", caddyLoading(1, "app.example.com"), exits(127), exact, stamp(soon), ""},
		{"a target that answers with none must be redeployed", caddyLoading(1, "app.example.com"), "", "-", "", caddyNoCertificateOperation},
		{"a target that could not be asked says why", caddyLoading(1, "app.example.com"), exits(255), exits(255), "", "its certificates were not read: SSH certificates for edge: exit 255: refused"},
		{"one of two reported names the other unread", caddyLoading(2, "app.example.com", "other.example.org"), exits(127), exact, "", "the edge loads 2 certificates from files and its target reports 1; " + edge.Redeploy},
		{"a certificate that does not parse", caddyLoading(1, "app.example.com"), "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n", "-", "", "its certificate did not parse"},
	} {
		t.Run(test.name, func(t *testing.T) {
			e := newEstate(t, replies{"ssh edge routes": []byte(test.config)})
			for operation, said := range map[string]string{"ssh edge certificates": test.all, "ssh edge certificate": test.one} {
				if e.answers[operation] = []byte(said); said == "-" {
					delete(e.answers, operation)
				}
			}
			routes, err := e.controller().caddyRoutes(t.Context())
			if err != nil || len(routes) == 0 {
				t.Fatalf("%+v, %v", routes, err)
			}
			route, expires := routes[len(routes)-1], ""
			if route.Certificate != nil {
				expires = route.Certificate.ExpiresOn
			}
			if expires != test.expires || !strings.HasPrefix(route.CertificateUnread, test.unread) || (route.CertificateUnread == "") != (test.unread == "") {
				t.Errorf("%+v", route)
			}
		})
	}
}
