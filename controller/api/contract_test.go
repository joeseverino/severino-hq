package api

import (
	"net/netip"
	"slices"
	"testing"
)

func TestKeywordReadsWhatTheContractStates(t *testing.T) {
	branch, err := Keyword("GitHubDeliverySpec", "properties", "branch", "default")
	if err != nil || branch == "" {
		t.Fatalf("branch default = %q, %v", branch, err)
	}
	if !MustPattern("GitHubDeliverySpec", "properties", "branch").MatchString(branch) {
		t.Errorf("the default branch %q does not match its own pattern", branch)
	}
}

// A keyword the contract does not state is an error, so nothing derived from
// it can pass by being empty.
func TestKeywordFailsClosed(t *testing.T) {
	// Each case below but the first asks this of a schema that exists.
	MustPattern("CaddyRouteSpec", "properties", "domain")
	for name, path := range map[string][]string{
		"no such schema":   {"NoSuchSchema", "pattern"},
		"no such keyword":  {"CaddyRouteSpec", "properties", "domain", "default"},
		"not a string":     {"CaddyRouteSpec", "properties", "domain", "maxLength"},
		"not an object":    {"CaddyRouteSpec", "type", "pattern"},
		"an object itself": {"CaddyRouteSpec", "properties"},
	} {
		t.Run(name, func(t *testing.T) {
			if value, err := Keyword(path[0], path[1:]...); err == nil {
				t.Errorf("Keyword(%v) = %q, want an error", path, value)
			}
			defer func() {
				if recover() == nil {
					t.Errorf("MustKeyword(%v) did not panic", path)
				}
			}()
			MustKeyword(path[0], path[1:]...)
		})
	}
	if limit, err := Limit("CaddyRouteSpec", "properties", "domain", "pattern"); err == nil {
		t.Errorf("a pattern read as the limit %d", limit)
	}
	if limit := MustLimit("AnalyticsRow", "properties", "value", "maxLength"); limit <= 0 {
		t.Errorf("limit = %d", limit)
	}
	if prefixes, err := Prefixes("CaddyRouteSpec", "properties", "domain", "pattern"); err == nil {
		t.Errorf("a pattern read as the ranges %v", prefixes)
	}
	if prefixes, err := Prefixes("TLSConsumerKind", "enum"); err == nil {
		t.Errorf("names read as the ranges %v", prefixes)
	}
}

func TestPrefixesReadsTheTailnetsRanges(t *testing.T) {
	prefixes := MustPrefixes("TailnetRange", "enum")
	if !slices.ContainsFunc(prefixes, func(p netip.Prefix) bool { return p.Addr().Is4() }) || !slices.ContainsFunc(prefixes, func(p netip.Prefix) bool { return p.Addr().Is6() }) {
		t.Errorf("the tailnet's ranges are %v, want an IPv4 and an IPv6 range", prefixes)
	}
}
