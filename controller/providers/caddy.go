package providers

import (
	"cmp"
	"context"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"net/netip"
	"slices"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/edge"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Caddy routes: read from each server's Caddy config over SSH. What a
// server serves changes in git alone (caddy_publish.go).

const caddyRole = "caddy"

// Why a route carries no certificate, when the server could not say.
const (
	caddySomeUnreported     = "the server loads %d certificates from files and its receiver reports %d"
	caddyManagesCertificate = "Caddy manages this name's certificate itself, and the server reports only the certificate it loads from a file"
)

// outdated is what to do about a receiver of version, "" where it is as new as
// needed. One that says none is older than those that do.
func outdated(version, needed string) string {
	runs, _ := strconv.Atoi(version)
	if oldest, _ := strconv.Atoi(needed); runs < oldest {
		return edge.Redeploy(needed)
	}
	return ""
}

// caddyConfig is the part of a receiver's routes answer a reading needs: its
// version, whether Caddy runs, the files installed, and Caddy's JSON config,
// which is there while it does.
type caddyConfig struct {
	Version   string              `json:"version"`
	Running   *bool               `json:"running"`
	Installed *runtime.CaddyFiles `json:"installed"`
	Apps      struct {
		HTTP struct {
			Servers map[string]caddyServer `json:"servers"`
		} `json:"http"`
		TLS struct {
			Certificates struct {
				LoadFiles []caddyLoadedFile `json:"load_files"`
			} `json:"certificates"`
		} `json:"tls"`
	} `json:"apps"`
}

type caddyServer struct {
	Routes []caddyRoute `json:"routes"`
}

// caddyRoute is caddyhttp.Route: matcher sets and a handler chain.
type caddyRoute struct {
	Match  []caddyMatch   `json:"match"`
	Handle []caddyHandler `json:"handle"`
	Group  string         `json:"group"`
}

// caddyHandler is one handler module. A subroute nests routes; a reverse
// proxy names upstreams and may route its responses again. A fixed answer has
// a status, or closes the connection.
type caddyHandler struct {
	Handler        string                `json:"handler"`
	Upstreams      []caddyUpstream       `json:"upstreams"`
	Routes         []caddyRoute          `json:"routes"`
	HandleResponse []caddyResponseRoutes `json:"handle_response"`
	StatusCode     json.RawMessage       `json:"status_code"`
	Abort          bool                  `json:"abort"`
}

type caddyUpstream struct {
	Dial string `json:"dial"`
}

type caddyResponseRoutes struct {
	Routes []caddyRoute `json:"routes"`
}

// caddyLoadedFile is tls.certificates.load_files: a certificate Caddy loads
// from disk rather than obtaining itself.
type caddyLoadedFile struct {
	Certificate string `json:"certificate"`
}

func (r *Registry) admitCaddy() {
	read(r, runtime.ResourceKindCaddyRoute, r.caddyRoutes)
	read(r, runtime.ResourceKindCaddyServer, r.caddyServers)
	act(r, runtime.ActionCaddyRoutePublish, r.caddyPublish)
}

// caddyConfig is what the receiver on ref's host answers routes, once a sweep.
func (r *Registry) caddyConfig(ctx context.Context, ref string) (caddyConfig, error) {
	return cached(ctx, "caddy routes "+ref, func() (config caddyConfig, err error) {
		payload, err := r.Commands.SSH(ctx, ref, edge.OperationRoutes, nil)
		if err != nil {
			return config, err
		}
		if err = json.Unmarshal(payload, &config); err != nil {
			r.Commands.record("SSH "+edge.OperationRoutes+" for "+ref, ref, "config did not decode")
			err = &ProviderError{Message: "Caddy's config did not decode", Err: err}
		}
		return config, err
	})
}

// caddyServers is one record for each server whose Caddy HQ manages. One whose
// receiver is older than this controller needs says so, and that is what to do.
func (r *Registry) caddyServers(ctx context.Context) ([]runtime.CaddyServerRecord, error) {
	return eachConnection(ctx, r.Supplied.RoleRefs(caddyRole), oneRecord(ctx, func(ctx context.Context, ref string) (runtime.CaddyServerRecord, error) {
		config, err := r.caddyConfig(ctx, ref)
		record := runtime.CaddyServerRecord{ConnectionRef: ref, Running: config.Running == nil || *config.Running, Installed: config.Installed, Outdated: outdated(config.Version, edge.Needed), OutdatedElsewhere: outdated(config.Version, edge.NeededElsewhere)}
		return record, err
	}))
}

// caddyRoutes reads the SSH connections declared as Caddy hosts. Only while no
// connection declares a role is every SSH connection asked, so a fleet that
// never declared one still discovers its servers; a declared fleet never logs in
// to a machine to find out it runs no Caddy. A host that does not answer is
// skipped, its failure recorded as a step, so one down server is not a blackout.
func (r *Registry) caddyRoutes(ctx context.Context) ([]runtime.CaddyRouteRecord, error) {
	refs := r.Supplied.RoleRefs(caddyRole)
	declared := len(refs) > 0
	if !declared {
		refs = r.Supplied.SSHRefs()
	}
	return eachConnection(ctx, refs, func(ref string) ([]runtime.CaddyRouteRecord, error) {
		config, err := r.caddyConfig(ctx, ref)
		if err != nil {
			if !declared {
				err = nil
			}
			return nil, err
		}
		// Not offered now, which is no failed read: a stopped Caddy is no server
		// with none, so the routes read before are kept and said as last read.
		if config.Running != nil && !*config.Running {
			refuse(ctx, runtime.PartWhole, ref, "", &ProviderError{Message: "Caddy is not running", Failure: runtime.FailureClassUnoffered})
			return nil, nil
		}
		certificates, unread := r.caddyServed(ctx, ref, config)
		routes := caddyRouteRecords(config, ref)
		for i := range routes {
			if routes[i].Certificate = coveringCertificate(routes[i].Domain, certificates); routes[i].Certificate == nil {
				routes[i].CertificateUnread = cmp.Or(unread, caddyManagesCertificate)
			}
		}
		return routes, nil
	})
}

// caddyRouteRecords is one record per hostname, the first route naming a host
// deciding it. Servers are read in name order so the result is stable.
func caddyRouteRecords(config caddyConfig, ref string) []runtime.CaddyRouteRecord {
	records := []runtime.CaddyRouteRecord{}
	seen := map[string]bool{}
	for _, name := range sortedKeys(config.Apps.HTTP.Servers) {
		for _, route := range config.Apps.HTTP.Servers[name].Routes {
			hosts := route.hosts()
			if len(hosts) == 0 {
				continue
			}
			destinations := caddyUpstreams(route.Handle, nil)
			upstream := ""
			if len(destinations) == 1 {
				upstream = destinations[0]
			}
			for _, host := range hosts {
				// An address is Caddy's own to answer at, as its health check is, and no site's name.
				if _, err := netip.ParseAddr(host); err == nil || seen[host] {
					continue
				}
				seen[host] = true
				records = append(records, runtime.CaddyRouteRecord{
					ConnectionRef: ref, Domain: host, Upstream: upstream, ToRequestedHost: toRequestedHost(upstream), Admits: caddyAdmits(config, host),
				})
			}
		}
	}
	return records
}

// caddyUpstreams is every distinct address a handler chain forwards to,
// however deeply Caddy nested it, in the order first named.
func caddyUpstreams(handlers []caddyHandler, found []string) []string {
	for _, handler := range handlers {
		if handler.Handler == "reverse_proxy" {
			for _, upstream := range handler.Upstreams {
				if dial := strings.TrimSpace(upstream.Dial); dial != "" && !slices.Contains(found, dial) {
					found = append(found, dial)
				}
			}
		}
		for _, route := range handler.Routes {
			found = caddyUpstreams(route.Handle, found)
		}
		for _, response := range handler.HandleResponse {
			for _, route := range response.Routes {
				found = caddyUpstreams(route.Handle, found)
			}
		}
	}
	return found
}

// requestedHost is an upstream naming the host each request names, with an
// optional fixed port.
var requestedHost = api.MustPattern("CaddyRequestedHost")

func toRequestedHost(upstream string) bool {
	return requestedHost.MatchString(strings.TrimSpace(upstream))
}

// caddyServed is every certificate this server loads from a file, and why a
// route none of them covers names no certificate.
func (r *Registry) caddyServed(ctx context.Context, ref string, config caddyConfig) ([]runtime.ProxyCertificate, string) {
	loaded := map[string]bool{}
	for _, file := range config.Apps.TLS.Certificates.LoadFiles {
		loaded[file.Certificate] = true
	}
	if len(loaded) == 0 {
		return nil, caddyManagesCertificate
	}
	leaves, err := r.Commands.SSH(ctx, ref, edge.OperationCertificates, nil)
	if err != nil {
		return nil, "its certificates were not read: " + err.Error()
	}
	certificates, err := pemCertificates(leaves)
	if err != nil {
		return nil, "its certificate did not parse: " + err.Error()
	}
	if len(certificates) < len(loaded) {
		return certificates, fmt.Sprintf(caddySomeUnreported, len(loaded), len(certificates))
	}
	return certificates, ""
}

// pemCertificates is every certificate in a PEM bundle, in the order given.
// Only public facts are kept; any other block is skipped, never recorded.
func pemCertificates(data []byte) ([]runtime.ProxyCertificate, error) {
	found := []runtime.ProxyCertificate{}
	for {
		var block *pem.Block
		block, data = pem.Decode(data)
		if block == nil {
			return found, nil
		}
		if block.Type != "CERTIFICATE" {
			continue
		}
		leaf, err := x509.ParseCertificate(block.Bytes)
		if err != nil {
			return nil, err
		}
		found = append(found, caddyCertificateFacts(leaf))
	}
}

func caddyCertificateFacts(leaf *x509.Certificate) runtime.ProxyCertificate {
	domains := []string{}
	for _, name := range leaf.DNSNames {
		if name = hostname(name); name != "" && !slices.Contains(domains, name) {
			domains = append(domains, name)
		}
	}
	name := leaf.Subject.CommonName
	if name == "" && len(domains) > 0 {
		name = domains[0]
	}
	return runtime.ProxyCertificate{Name: name, Provider: issuerName(leaf), ExpiresOn: stamp(leaf.NotAfter), Domains: domains}
}

// coveringCertificate is the loaded certificate a name is served with: one
// naming the host over one covering it by wildcard, then the one valid
// longest, which is how Caddy chooses among the certificates it holds.
func coveringCertificate(domain string, certificates []runtime.ProxyCertificate) *runtime.ProxyCertificate {
	name := hostname(domain)
	var best *runtime.ProxyCertificate
	bestExact := false
	for i := range certificates {
		certificate := &certificates[i]
		names := nameSet(certificate.Domains)
		if !certificateCovers(name, names) {
			continue
		}
		exact := names[name]
		if best == nil || (exact && !bestExact) || (exact == bestExact && certificate.ExpiresOn > best.ExpiresOn) {
			best, bestExact = certificate, exact
		}
	}
	if best == nil {
		return nil
	}
	chosen := *best
	return &chosen
}

// certificateCovers is whether one of names covers domain, as TLS and Caddy's
// host matcher both read a wildcard: a * stands for any one label.
func certificateCovers(domain string, names map[string]bool) bool {
	labels := strings.Split(hostname(domain), ".")
	for name := range names {
		if slices.EqualFunc(strings.Split(name, "."), labels, func(each, label string) bool { return each == "*" || each == label }) {
			return true
		}
	}
	return false
}

func nameSet(names []string) map[string]bool {
	set := map[string]bool{}
	for _, name := range names {
		set[name] = true
	}
	return set
}
