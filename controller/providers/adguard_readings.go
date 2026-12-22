package providers

import (
	"context"
	"fmt"
	"net/netip"
	"net/url"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/providers/adguardapi"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

func address(value string) string {
	parsed, err := netip.ParseAddr(strings.TrimSpace(value))
	if err != nil {
		return ""
	}
	return parsed.String()
}

func clientRecords(payload adguardapi.Clients, ref string) []runtime.AdGuardClientRecord {
	found := []runtime.AdGuardClientRecord{}
	claimed := map[string]bool{}
	for _, client := range deref(payload.Clients) {
		ids := []string{}
		for _, value := range deref(client.Ids) {
			if id := strings.TrimSpace(value); id != "" {
				ids = append(ids, id)
			}
		}
		addresses := distinctNames(ids, address)
		for _, ip := range addresses {
			claimed[ip] = true
		}
		found = append(found, runtime.AdGuardClientRecord{ConnectionRef: ref, Name: deref(client.Name), Source: "persistent", Ids: ids, Addresses: addresses, UseGlobalSettings: client.UseGlobalSettings, FilteringEnabled: client.FilteringEnabled})
	}
	for _, client := range deref(payload.AutoClients) {
		ip := address(deref(client.Ip))
		if ip == "" || claimed[ip] {
			continue
		}
		claimed[ip] = true
		found = append(found, runtime.AdGuardClientRecord{ConnectionRef: ref, Name: deref(client.Name), Source: strings.ToLower(deref(client.Source)), Ids: []string{ip}, Addresses: []string{ip}})
	}
	return found
}

func (r *Registry) adguardClients(ctx context.Context) ([]runtime.AdGuardClientRecord, error) {
	return eachConnection(ctx, r.refs(runtime.ConnectionProviderAdGuard), func(ref string) ([]runtime.AdGuardClientRecord, error) {
		payload, err := json200(r.adguard(ref).ClientsStatusWithResponse(ctx))
		if err != nil {
			return nil, fmt.Errorf("adguard client list: %w", err)
		}
		return clientRecords(payload, ref), nil
	})
}

// upstream parses one upstream_dns line, or reports false for a comment, a
// blank line or a scheme AdGuard would not use.
func upstream(value string) (runtime.UpstreamRecord, bool) {
	line := strings.TrimSpace(value)
	domains := []string{}
	if strings.HasPrefix(line, "[/") && strings.Contains(line, "/]") {
		scope, rest, _ := strings.Cut(line[2:], "/]")
		line = strings.TrimSpace(rest)
		for part := range strings.SplitSeq(scope, "/") {
			if name := hostname(part); name != "" {
				domains = append(domains, name)
			}
		}
	}
	if line == "" || strings.HasPrefix(line, "#") {
		return runtime.UpstreamRecord{}, false
	}
	scheme, rest, hasScheme := strings.Cut(line, "://")
	if !hasScheme {
		scheme, rest = "", line
	}
	scheme = strings.ToLower(scheme)
	transport, ok := map[string]string{"": "dns", "udp": "dns", "tcp": "dns", "tls": "tls", "https": "https", "h3": "https", "quic": "quic", "sdns": "dnscrypt"}[scheme]
	if !ok {
		return runtime.UpstreamRecord{}, false
	}
	host := ""
	if scheme != "sdns" {
		parsed, err := url.Parse("dns://" + rest)
		if err != nil {
			return runtime.UpstreamRecord{}, false
		}
		host = parsed.Hostname()
	}
	return runtime.UpstreamRecord{Host: host, Transport: transport, Domains: domains}, true
}

// adguardDNS reads each server's posture, each part from its own endpoint. A part
// whose read is refused is left out of the record.
func (r *Registry) adguardDNS(ctx context.Context) ([]runtime.AdGuardDNSRecord, error) {
	return eachConnection(ctx, r.refs(runtime.ConnectionProviderAdGuard), func(ref string) ([]runtime.AdGuardDNSRecord, error) {
		found := []runtime.AdGuardDNSRecord{}
		client := r.adguard(ref)
		status, err := json200(client.StatusWithResponse(ctx))
		if err != nil {
			return nil, fmt.Errorf("adguard status: %w", err)
		}
		// Null, absent and [] all mean AdGuard listens on no address.
		addresses := deref(status.DnsAddresses)
		if addresses == nil {
			addresses = []string{}
		}
		record := runtime.AdGuardDNSRecord{ConnectionRef: ref, Version: deref(status.Version), Running: status.Running, ProtectionEnabled: status.ProtectionEnabled, DNSAddresses: addresses}
		if info, err := json200(client.DnsInfoWithResponse(ctx)); err != nil {
			refuse(ctx, runtime.PartUpstreams, ref, "", err)
		} else {
			upstreams := []runtime.UpstreamRecord{}
			for _, line := range deref(info.UpstreamDns) {
				if parsed, ok := upstream(line); ok {
					upstreams = append(upstreams, parsed)
				}
			}
			record.Upstreams, record.UpstreamMode, record.DnssecEnabled = &upstreams, new(string(deref(info.UpstreamMode))), info.DnssecEnabled
		}
		if info, err := json200(client.FilteringStatusWithResponse(ctx)); err != nil {
			refuse(ctx, runtime.PartFiltering, ref, "", err)
		} else {
			lists, rules := 0, 0
			for _, filter := range deref(info.Filters) {
				if deref(filter.Enabled) {
					lists++
					rules += int(deref(filter.RulesCount))
				}
			}
			record.FilteringEnabled, record.FilterLists, record.FilterRules = info.Enabled, &lists, &rules
		}
		if info, err := json200(client.GetQueryLogConfigWithResponse(ctx)); err != nil {
			refuse(ctx, runtime.PartQueryLog, ref, "", err)
		} else {
			record.QuerylogEnabled, record.AnonymizeClientIP = info.Enabled, info.AnonymizeClientIp
			if info.Interval != nil {
				record.QuerylogRetentionHours = new(roundTo(*info.Interval/float64(time.Hour/time.Millisecond), 2))
			}
		}
		if info, err := json200(client.RewriteSettingsGetWithResponse(ctx)); err != nil {
			refuse(ctx, runtime.PartRewrites, ref, "", err)
		} else {
			record.RewritesEnabled = info.Enabled
		}
		found = append(found, record)
		return found, nil
	})
}
