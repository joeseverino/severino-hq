package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"iter"
	"net/http"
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

// Why a route's certificate was not read, where its name was not asked or the
// server showed another's.
const (
	caddyWildcard     = "a wildcard is no one name to ask for"
	caddyWithoutTLS   = "it is served on port 80 alone, without TLS"
	caddyAnothersName = "the server shows a certificate that does not cover this name"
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
	} `json:"apps"`
}

type caddyServer struct {
	Listen []string     `json:"listen"`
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

// caddyResponseRoutes is what becomes of an answer: another status for it, or
// routes the request takes in its place.
type caddyResponseRoutes struct {
	StatusCode json.RawMessage `json:"status_code"`
	Routes     []caddyRoute    `json:"routes"`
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
		routes := caddyRouteRecords(config, ref)
		return routes, r.caddyShown(ctx, ref, config, routes)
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
			upstream, signIns, several := caddyForwards(route.Handle)
			for _, host := range hosts {
				// An address is Caddy's own to answer at, as its health check is, and no site's name.
				if _, err := netip.ParseAddr(host); err == nil || seen[host] {
					continue
				}
				seen[host] = true
				records = append(records, runtime.CaddyRouteRecord{
					ConnectionRef: ref, Domain: host, Upstream: upstream, SignIns: signIns, Several: several, ToRequestedHost: toRequestedHost(upstream), Admits: caddyAdmits(config, host),
				})
			}
		}
	}
	return records
}

// caddyForwards is the one address a chain hands a site's requests to, those it
// asks who is signed in, and, where more than one is left once those are taken
// out, each of them in place of the one.
func caddyForwards(handlers []caddyHandler) (string, []string, []string) {
	apps, signIns, several := []string{}, []string{}, []string{}
	for handler := range caddyProxies(handlers) {
		into := &apps
		if handler.signsIn() {
			into = &signIns
		}
		for _, each := range handler.Upstreams {
			if dial := strings.TrimSpace(each.Dial); dial != "" && !slices.Contains(*into, dial) {
				*into = append(*into, dial)
			}
		}
	}
	// A sign-in's own pages are proxied to it as an app's are.
	apps = slices.DeleteFunc(apps, func(dial string) bool { return slices.Contains(signIns, dial) })
	switch len(apps) {
	case 0:
		return "", signIns, several
	case 1:
		return apps[0], signIns, several
	}
	return "", signIns, apps
}

// caddyProxies is each reverse proxy of a handler chain, however deeply Caddy
// nested it, in the order it runs them.
func caddyProxies(handlers []caddyHandler) iter.Seq[caddyHandler] {
	return func(yield func(caddyHandler) bool) {
		for _, handler := range handlers {
			if handler.Handler == "reverse_proxy" && !yield(handler) {
				return
			}
			routes := slices.Clone(handler.Routes)
			for _, response := range handler.HandleResponse {
				routes = append(routes, response.Routes...)
			}
			for _, route := range routes {
				for inner := range caddyProxies(route.Handle) {
					if !yield(inner) {
						return
					}
				}
			}
		}
	}
}

// requestedHost is an upstream naming the host each request names, with an
// optional fixed port.
var requestedHost = api.MustPattern("CaddyRequestedHost")

func toRequestedHost(upstream string) bool {
	return requestedHost.MatchString(strings.TrimSpace(upstream))
}

// caddyShown gives each route the certificate its server shows for its name, or
// why there is none, and whether the site answered over the same connection.
func (r *Registry) caddyShown(ctx context.Context, ref string, config caddyConfig, routes []runtime.CaddyRouteRecord) error {
	names, asked, questions := []string{}, []*runtime.CaddyRouteRecord{}, []question{}
	for i := range routes {
		route := &routes[i]
		switch {
		case strings.Contains(route.Domain, "*"):
			route.CertificateUnread = caddyWildcard
		case config.withoutTLS(route.Domain):
			route.CertificateUnread = caddyWithoutTLS
		default:
			names, asked, questions = append(names, route.Domain), append(asked, route), append(questions, answersFor(route))
		}
	}
	_, peers, err := r.peersAt(ctx, ref, names, questions...)
	for i, peer := range peers {
		asked[i].Certificate, asked[i].CertificateUnread = shownCertificate(names[i], peer)
		asked[i].Answers = peer.answers
	}
	return err
}

// answersFor asks a route's site as a publish does (edge.Ask). One that lets
// in only some addresses may close the connection on HQ alone, which says
// nothing of the site.
func answersFor(route *runtime.CaddyRouteRecord) question {
	forwards := route.Upstream != "" || len(route.Several)+len(route.SignIns) > 0
	return func(ctx context.Context, door http.RoundTripper) *bool {
		answers, err := edge.Ask(ctx, door, route.Domain, forwards)
		if err != nil && ctx.Err() == nil && route.Admits != nil && !slices.Equal(*route.Admits, anywhere) {
			return nil
		}
		return answers
	}
}

// withoutTLS is whether each server that answers host listens on port 80 alone,
// where Caddy speaks no TLS.
func (c caddyConfig) withoutTLS(host string) bool {
	for _, server := range c.Apps.HTTP.Servers {
		secure := len(server.Listen) == 0 || slices.ContainsFunc(server.Listen, func(address string) bool { return !strings.HasSuffix(address, ":80") })
		if secure && slices.ContainsFunc(server.Routes, func(route caddyRoute) bool { return certificateCovers(host, nameSet(route.hosts())) }) {
			return false
		}
	}
	return true
}

// shownCertificate is the public facts of the certificate a server showed for
// domain, one that has expired or whose authority is not trusted included, since
// that is when a person needs them.
func shownCertificate(domain string, peer TLSPeer) (*runtime.ProxyCertificate, string) {
	leaf := peer.leaf
	if leaf == nil {
		return nil, peer.err.Error()
	}
	if leaf.VerifyHostname(domain) != nil {
		return nil, caddyAnothersName
	}
	domains := distinctNames(leaf.DNSNames, hostname)
	return &runtime.ProxyCertificate{Name: cmp.Or(leaf.Subject.CommonName, domains[0]), Provider: issuerName(leaf), NotBefore: stamp(leaf.NotBefore), ExpiresOn: stamp(leaf.NotAfter), Domains: domains}, ""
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
