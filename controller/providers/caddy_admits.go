package providers

import (
	"cmp"
	"encoding/json"
	"errors"
	"net/netip"
	"slices"
	"strconv"
	"strings"
)

// Who a Caddy site lets in, by the address a request comes from. The
// configuration is walked in the order Caddy runs it, and each answer is an
// upper bound: a route that refuses everyone outside a set of addresses
// (`not remote_ip`) leaves that set for all that follows it, while a request
// answered before one is answered to anybody. A handler or a matcher this does
// not know, met before that is settled, leaves the site unread.

// anywhere is the ranges a site that refuses no address admits.
var anywhere = []string{"0.0.0.0/0", "::/0"}

// caddyMatchers is one matcher set by its matchers' names: a request matches
// when each of them does.
type caddyMatchers map[string]json.RawMessage

// caddyMatch is a route's matcher set: the hosts it names, nil for none, and its other matchers.
type caddyMatch struct {
	Host   []string
	others caddyMatchers
}

func (m *caddyMatch) UnmarshalJSON(data []byte) error {
	var named struct {
		Host []string `json:"host"`
	}
	if err := errors.Join(json.Unmarshal(data, &named), json.Unmarshal(data, &m.others)); err != nil {
		return err
	}
	delete(m.others, "host")
	for _, host := range named.Host {
		if strings.TrimSpace(host) != "" {
			m.Host = append(m.Host, hostname(host))
		}
	}
	return nil
}

func (r caddyRoute) hosts() []string {
	hosts := []string{}
	for _, set := range r.Match {
		hosts = append(hosts, set.Host...)
	}
	return hosts
}

var (
	// byRequest is the matchers that say nothing of where a request comes from.
	byRequest = []string{"header", "header_regexp", "method", "path", "path_regexp", "protocol", "query"}
	// passing is the handlers that hand a request on, or answer only one that did not sign in.
	passing = []string{"authentication", "encode", "headers", "log_append", "map", "request_body", "rewrite", "tracing", "vars"}
)

// admission is who a chain of handlers lets in, whether no request it took is
// handed on, and whether it could not be read.
type admission struct {
	ranges []string
	ends   bool
	unread bool
}

// caddyAdmits is the addresses the sites that cover host answer, on every
// server that has one: empty where all are refused, and nil where one was not read.
func caddyAdmits(config caddyConfig, host string) *[]string {
	ranges, read := []string{}, false
	for _, server := range config.Apps.HTTP.Servers {
		covers := func(route caddyRoute) bool { return certificateCovers(host, nameSet(route.hosts())) }
		if !slices.ContainsFunc(server.Routes, covers) {
			continue
		}
		found := admittedBy(host, server.Routes)
		// A request nothing answers gets an empty page, whoever sent it.
		if found.unread || !found.ends && len(found.ranges) == 0 {
			return nil
		}
		// Where no address is refused, the sign-in alone says who is let in, and no range is that.
		if slices.Contains(found.ranges, anywhere[0]) && slices.ContainsFunc(server.Routes, func(route caddyRoute) bool {
			_, signIns, _ := caddyForwards(route.Handle)
			return covers(route) && len(signIns) > 0
		}) {
			return nil
		}
		ranges, read = append(ranges, found.ranges...), true
	}
	if !read {
		return nil
	}
	if slices.Contains(ranges, anywhere[0]) {
		return &anywhere
	}
	slices.Sort(ranges)
	ranges = slices.Compact(ranges)
	return &ranges
}

func admittedBy(host string, routes []caddyRoute) admission {
	found := admission{}
	// A request takes the first route of a group it matches and no other.
	// spent is each group a route of which handed requests on: every request,
	// so the rest of the group is never met, or only those it matched, which
	// pass the rest by, so what follows is unread.
	spent := map[string]bool{}
	for _, route := range routes {
		sets, taken := setsFor(host, route.Match)
		all, passed := spent[route.Group]
		if !taken || all {
			continue
		}
		if passed {
			return admission{unread: true}
		}
		inner := handledBy(host, route.Handle)
		if outside, ok := outsideOf(sets); ok && inner.ends && !inner.unread && len(inner.ranges) == 0 {
			return admission{ranges: append(found.ranges, outside...), ends: true}
		}
		if inner.unread {
			return inner
		}
		if len(sets) > 0 && (inner.ends || len(inner.ranges) > 0) {
			if within, ok := remoteOf(sets); ok {
				if slices.Contains(inner.ranges, anywhere[0]) {
					inner.ranges = within
				}
			} else if !matchesByRequest(sets) {
				return admission{unread: true}
			}
		}
		found.ranges = append(found.ranges, inner.ranges...)
		if inner.ends && len(sets) == 0 {
			found.ends = true
			return found
		}
		if route.Group != "" && !inner.ends {
			spent[route.Group] = len(sets) == 0
		}
	}
	return found
}

func handledBy(host string, handlers []caddyHandler) admission {
	found := admission{}
	for _, handler := range handlers {
		switch {
		case slices.Contains(passing, handler.Handler), handler.signsIn():
		case handler.Handler == "subroute":
			inner := admittedBy(host, handler.Routes)
			found = admission{ranges: append(found.ranges, inner.ranges...), ends: inner.ends, unread: inner.unread}
			if found.ends || found.unread {
				return found
			}
		case handler.refuses():
			found.ends = true
			return found
		case handler.answers():
			return admission{ranges: anywhere, ends: true}
		default:
			return admission{unread: true}
		}
	}
	return found
}

// refuses is whether a fixed answer serves nothing: a redirect, a refusal or a closed connection.
func (h caddyHandler) refuses() bool {
	return h.Handler == "static_response" && (h.Abort || h.status() >= 300)
}

// answers is whether every request gets the site: a proxied service or a fixed page.
func (h caddyHandler) answers() bool {
	return h.Handler == "static_response" && h.status() > 0 || h.Handler == "reverse_proxy" && len(h.HandleResponse) == 0
}

// signsIn is whether it asks a service who sent each request and hands on those
// that service lets in, as forward_auth does: a proxied call with an answer
// routed on through handlers that all pass, where any other goes to the browser.
func (h caddyHandler) signsIn() bool {
	return h.Handler == "reverse_proxy" && slices.ContainsFunc(h.HandleResponse, func(response caddyResponseRoutes) bool {
		return len(response.StatusCode) == 0 && !slices.ContainsFunc(response.Routes, func(route caddyRoute) bool {
			return slices.ContainsFunc(route.Handle, func(each caddyHandler) bool {
				return each.Handler != "copy_response_headers" && !slices.Contains(passing, each.Handler)
			})
		})
	})
}

// status is a fixed answer's, a number or its text, 200 where none is said and
// 0 where it is decided for each request.
func (h caddyHandler) status() int {
	status, _ := strconv.Atoi(strings.Trim(cmp.Or(string(h.StatusCode), "200"), `"`))
	return status
}

// setsFor is the matchers beside the host of each set a request for host can
// meet, and whether there is one; none where the route takes every request.
func setsFor(host string, match []caddyMatch) ([]caddyMatchers, bool) {
	sets := []caddyMatchers{}
	for _, set := range match {
		if set.Host != nil && !certificateCovers(host, nameSet(set.Host)) {
			continue
		}
		if len(set.others) == 0 {
			return nil, true
		}
		sets = append(sets, set.others)
	}
	return sets, len(sets) > 0 || len(match) == 0
}

// outsideOf is the ranges sets leaves alone when it takes every request from
// outside them: one matcher set that is `not remote_ip` and nothing more.
func outsideOf(sets []caddyMatchers) ([]string, bool) {
	if len(sets) != 1 || len(sets[0]) != 1 {
		return nil, false
	}
	inside := []caddyMatchers{}
	if json.Unmarshal(sets[0]["not"], &inside) != nil {
		return nil, false
	}
	return remoteOf(inside)
}

// remoteOf is the ranges a request must come from to match one of sets, where
// each says so in addresses and prefixes alone.
func remoteOf(sets []caddyMatchers) ([]string, bool) {
	ranges := []string{}
	for _, set := range sets {
		var remote struct {
			Ranges []string `json:"ranges"`
		}
		if json.Unmarshal(set["remote_ip"], &remote) != nil || len(remote.Ranges) == 0 {
			return nil, false
		}
		for _, each := range remote.Ranges {
			_, prefix := netip.ParsePrefix(each)
			_, address := netip.ParseAddr(each)
			if prefix != nil && address != nil {
				return nil, false
			}
		}
		ranges = append(ranges, remote.Ranges...)
	}
	return ranges, len(ranges) > 0
}

func matchesByRequest(sets []caddyMatchers) bool {
	for _, set := range sets {
		for name := range set {
			if !slices.Contains(byRequest, name) {
				return false
			}
		}
	}
	return true
}
