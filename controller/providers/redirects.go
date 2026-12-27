package providers

import (
	"context"
	"net/url"
	"regexp"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/cfapi"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Cloudflare redirects as records: which names a rule matches and where it sends
// them. A rule's names come from its expression (http.host comparisons and URL
// literals, or every name of its zone where it matches all of them); a page rule's from its URL pattern. A target is a static URL or an
// expression; its host is the first URL literal it names.

// redirectPhase is the dynamic redirect phase: zone Single Redirects.
const redirectPhase = "http_request_dynamic_redirect"

const (
	redirectSourceRule     = "rule"
	redirectSourcePageRule = "page_rule"
	pageRuleForwarding     = "forwarding_url"
	pageRuleActive         = "active"
	redirectAction         = "redirect"
)

var (
	redirectHostField = regexp.MustCompile(`http\.host\s*(?:eq|==|in|contains|wildcard|strict\s+wildcard)\s*(\{[^}]*\}|r?"[^"]*")`)
	redirectQuoted    = regexp.MustCompile(`"([^"]*)"`)
	redirectURL       = regexp.MustCompile(`https?://([A-Za-z0-9*.-]+)`)
)

// redirectHost is a hostname from a pattern: scheme, path, port and a leading
// "*" or "*." removed, kept as "*.name" when it was a wildcard.
func redirectHost(text string) string {
	value := strings.TrimSpace(text)
	if _, after, ok := strings.Cut(value, "://"); ok {
		value = after
	}
	value, _, _ = strings.Cut(value, "/")
	value, _, _ = strings.Cut(value, ":")
	wildcard := strings.HasPrefix(value, "*.")
	value = strings.TrimLeft(strings.TrimLeft(value, "*"), ".")
	name := hostname(value)
	if name == "" || strings.Contains(name, "*") {
		return ""
	}
	if wildcard {
		return "*." + name
	}
	return name
}

// expressionHosts is the hostnames a rule expression matches: the zone's own
// name and every one below it for the expression that matches every request,
// else those it names, none where it names none HQ can read.
func expressionHosts(expression, zone string) []string {
	if strings.Trim(expression, "() \t\n") == "true" {
		return []string{zone, "*." + zone}
	}
	found := []string{}
	for _, match := range redirectHostField.FindAllStringSubmatch(expression, -1) {
		for _, name := range redirectQuoted.FindAllStringSubmatch(match[1], -1) {
			found = append(found, name[1])
		}
	}
	for _, match := range redirectURL.FindAllStringSubmatch(expression, -1) {
		found = append(found, match[1])
	}
	return distinctNames(found, redirectHost)
}

// targetHost is the host a redirect target names: a URL's, or an expression's
// first URL literal.
func targetHost(target string) string {
	if strings.HasPrefix(target, "http://") || strings.HasPrefix(target, "https://") {
		parsed, err := url.Parse(target)
		if err != nil {
			return ""
		}
		return redirectHost(parsed.Hostname())
	}
	if match := redirectURL.FindStringSubmatch(target); match != nil {
		return redirectHost(match[1])
	}
	return ""
}

// ruleRecord is a Single Redirect rule as a record; false for any other action.
func ruleRecord(rule cfRulesetRule, zone string) (runtime.CloudflareRedirectRecord, bool, error) {
	if rule.Action != redirectAction {
		return runtime.CloudflareRedirectRecord{}, false, nil
	}
	parameters, err := cloudflareOptional[struct {
		FromValue *cfapi.RulesetsRedirectFromValue `json:"from_value"`
	}](rule.ActionParameters, nil)
	if err != nil {
		return runtime.CloudflareRedirectRecord{}, false, err
	}
	var from cfapi.RulesetsRedirectFromValue
	var status *int
	if parameters.FromValue != nil {
		from = *parameters.FromValue
		if from.StatusCode != 0 {
			code := int(from.StatusCode)
			status = &code
		}
	}
	target := from.TargetURL.Value
	if target == "" {
		target = from.TargetURL.Expression
	}
	description, preserve, enabled := rule.Description, from.PreserveQueryString, rule.Enabled == nil || *rule.Enabled
	return runtime.CloudflareRedirectRecord{
		Zone: zone, Source: redirectSourceRule, ID: rule.ID, Description: &description,
		Hostnames: expressionHosts(rule.Expression, zone), Target: target, TargetHost: targetHost(target),
		StatusCode: status, PreserveQueryString: &preserve, Enabled: enabled,
	}, true, nil
}

// pageRuleRecord is a forwarding page rule as a record; false for any other.
func pageRuleRecord(rule cfPageRule, zone string) (runtime.CloudflareRedirectRecord, bool, error) {
	index := slices.IndexFunc(rule.Actions, func(action cfPageRuleAction) bool { return action.ID == pageRuleForwarding })
	if index < 0 {
		return runtime.CloudflareRedirectRecord{}, false, nil
	}
	forwarding, err := cloudflareOptional[cfForwardingURL](rule.Actions[index].Value, nil)
	if err != nil {
		return runtime.CloudflareRedirectRecord{}, false, err
	}
	hosts := []string{}
	for _, target := range rule.Targets {
		if target.Target == "url" {
			hosts = append(hosts, target.Constraint.Value)
		}
	}
	status := rule.Status
	if status == "" {
		status = pageRuleActive
	}
	return runtime.CloudflareRedirectRecord{
		Zone: zone, Source: redirectSourcePageRule, ID: rule.ID, Hostnames: distinctNames(hosts, redirectHost),
		Target: forwarding.URL, TargetHost: targetHost(forwarding.URL), StatusCode: forwarding.StatusCode,
		Enabled: status == pageRuleActive,
	}, true, nil
}

// cloudflareRedirectRules is the redirect rules in the zone's dynamic redirect rulesets.
func (r *Registry) cloudflareRedirectRules(ctx context.Context, zoneID, zone, ref string) ([]runtime.CloudflareRedirectRecord, error) {
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, ref)
	rulesets, err := cloudflareCursorPages[cfRuleset]("ruleset", func(cursor *string) (vendorReply, error) {
		return client.ListZoneRulesetsWithResponse(ctx, zoneID, &cfapi.ListZoneRulesetsParams{Cursor: cursor, PerPage: new(cloudflareAccountPerPage)})
	})
	if err != nil {
		return nil, err
	}
	found := []runtime.CloudflareRedirectRecord{}
	for _, listed := range rulesets {
		if listed.Phase != redirectPhase {
			continue
		}
		ruleset, err := cloudflareOptional[cfRuleset](cloudflareResult(client.GetZoneRulesetWithResponse(ctx, zoneID, listed.ID)))
		if err != nil {
			return nil, err
		}
		for _, rule := range ruleset.Rules {
			record, ok, err := ruleRecord(rule, zone)
			if err != nil {
				return nil, err
			}
			if ok {
				found = append(found, record)
			}
		}
	}
	return found, nil
}

// cloudflarePageRedirects is the zone's forwarding page rules.
func (r *Registry) cloudflarePageRedirects(ctx context.Context, zoneID, zone, ref string) ([]runtime.CloudflareRedirectRecord, error) {
	rules, err := cloudflareOptional[[]cfPageRule](cloudflareResult(r.cloudflare(runtime.ConnectionProviderCloudflareAPI, ref).PageRulesListPageRulesWithResponse(ctx, zoneID)))
	if err != nil {
		return nil, err
	}
	found := []runtime.CloudflareRedirectRecord{}
	for _, rule := range rules {
		record, ok, err := pageRuleRecord(rule, zone)
		if err != nil {
			return nil, err
		}
		if ok {
			found = append(found, record)
		}
	}
	return found, nil
}

// cloudflareRedirects is every redirect on every zone each credential sees. A
// part refused on one zone is a refused part on that zone; every part refused
// on every zone is that connection refused.
func (r *Registry) cloudflareRedirects(ctx context.Context) ([]runtime.CloudflareRedirectRecord, error) {
	type source struct {
		part runtime.ReadingPartName
		read func(context.Context, string, string, string) ([]runtime.CloudflareRedirectRecord, error)
		zone cfapi.ZonesZone
	}
	return eachConnection(ctx, r.refs(runtime.ConnectionProviderCloudflareAPI), func(ref string) ([]runtime.CloudflareRedirectRecord, error) {
		zones, err := r.cloudflareZones(ctx, ref)
		if err != nil {
			return nil, err
		}
		sources := []source{}
		for _, zone := range namedZones(zones) {
			sources = append(sources, source{runtime.PartRules, r.cloudflareRedirectRules, zone}, source{runtime.PartPageRules, r.cloudflarePageRedirects, zone})
		}
		return gather(sources, "every zone refused its redirects", eachItem(ctx, func(ctx context.Context, from source) ([]runtime.CloudflareRedirectRecord, error) {
			return from.read(ctx, from.zone.ID, hostname(from.zone.Name), ref)
		}, func(from source, record runtime.CloudflareRedirectRecord) runtime.CloudflareRedirectRecord {
			record.ConnectionRef, record.AccountID = ref, from.zone.Account.ID
			return record
		}), func(from source, err error) { refuse(ctx, from.part, ref, hostname(from.zone.Name), err) })
	})
}
