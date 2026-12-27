package providers

import (
	"cmp"
	"context"
	"encoding/base64"
	"fmt"
	"net/netip"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/adguardapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// rewriteEnabled reads a rewrite's toggle; it is absent on AdGuard releases
// that predate per-rewrite toggles, which means enabled.
func rewriteEnabled(w adguardapi.RewriteEntry) bool { return w.Enabled == nil || *w.Enabled }

// rewritePair is the target or the update of a rewrite call: domain and
// answer only, so the toggle is left as AdGuard holds it.
func rewritePair(domain, answer string) adguardapi.RewriteEntry {
	return adguardapi.RewriteEntry{Domain: &domain, Answer: &answer}
}

func (r *Registry) admitAdGuard() {
	act(r, runtime.ActionAdGuardRewriteReconcile, r.adguardReconcile)
	act(r, runtime.ActionAdGuardRewriteDelete, r.adguardDelete)
	read(r, runtime.ResourceKindAdGuardRewrite, r.adguardInventory)
	read(r, runtime.ResourceKindAdGuardClient, r.adguardClients)
	read(r, runtime.ResourceKindAdGuardDNS, r.adguardDNS)
	read(r, runtime.ResourceKindAdGuardQuerySummary, r.adguardQueries)
	r.probe(runtime.ConnectionProviderAdGuard, r.adguardProbe)
}

// adguard is the generated client for one AdGuard connection. Within a sweep
// it reads each endpoint once, whichever kinds need it (cached). A connection
// that is missing or holds no login fails every call.
func (r *Registry) adguard(ref string) *adguardapi.ClientWithResponses {
	connection, err := r.Supplied.For(runtime.ConnectionProviderAdGuard, ref)
	login, missing := runtime.Need(connection.Login)
	doer := vendorDoer{r: r, vendor: "AdGuard Home", said: textSaid, err: cmp.Or(err, missing), cache: "adguard:" + ref, headers: map[string]string{"Authorization": "Basic " + base64.StdEncoding.EncodeToString([]byte(login.Username+":"+login.Password.Reveal()))}}
	return &adguardapi.ClientWithResponses{ClientInterface: &adguardapi.API{Server: strings.TrimRight(login.URL, "/") + adguardapi.ServerUrlControl + "/", Client: doer}}
}

func adguardRewrites(ctx context.Context, client *adguardapi.ClientWithResponses) (adguardapi.RewriteList, error) {
	rewrites, err := json200(client.RewriteListWithResponse(ctx))
	if err != nil {
		return nil, fmt.Errorf("rewrite list: %w", err)
	}
	return rewrites, nil
}

func (r *Registry) adguardReconcile(ctx context.Context, spec, _ runtime.AdGuardRewriteSpec) (Result, error) {
	client := r.adguard("")
	rewrites, err := adguardRewrites(ctx, client)
	if err != nil {
		return Result{}, err
	}
	desired := rewritePair(spec.Domain, spec.Answer)
	matches := matchingRewrites(rewrites, spec)
	if len(matches) > 1 {
		return Result{}, &ProviderError{Message: "AdGuard holds more than one " + rewriteFamily(spec.Answer) + " rewrite for " + spec.Domain}
	}
	var live adguardapi.RewriteEntry
	if len(matches) == 1 {
		live = matches[0]
	}
	changed := len(matches) == 0 || deref(live.Domain) != spec.Domain || deref(live.Answer) != spec.Answer
	if changed {
		if len(matches) == 1 {
			target := rewritePair(deref(live.Domain), deref(live.Answer))
			_, err = client.RewriteUpdateWithResponse(ctx, adguardapi.RewriteUpdate{Target: &target, Update: &desired})
		} else {
			_, err = client.RewriteAddWithResponse(ctx, desired)
		}
		if err != nil {
			return Result{}, fmt.Errorf("write rewrite: %w", err)
		}
	}
	status := runtime.AdGuardRewriteStatus{Domain: spec.Domain, Answer: spec.Answer, Enabled: rewriteEnabled(live)}
	if !status.Enabled {
		return Result{Changed: changed, Status: status, Conditions: []Condition{condition(runtime.ConditionDegraded, "Disabled", "The record is switched off in AdGuard, so the name does not resolve. Switch it on in AdGuard.")}, Message: "The AdGuard record is switched off."}, nil
	}
	message := "AdGuard record unchanged."
	if changed {
		message = "AdGuard record updated."
	}
	return result(changed, status, "Reconciled", "The AdGuard record is as HQ set it.", message), nil
}

// rewriteFamily is the record AdGuard reads an answer as: an IPv4 or an IPv6
// address, the special values A and AAAA, which pass that type upstream, or a
// name. HQ tells a name's rewrites apart by it (provider_adapters/adguard.py).
func rewriteFamily(answer string) string {
	address, err := netip.ParseAddr(answer)
	switch {
	case answer == "A" || err == nil && address.Is4():
		return "A"
	case answer == "AAAA" || err == nil:
		return "AAAA"
	}
	return "CNAME"
}

// matchingRewrites is what AdGuard holds of the record spec declares: its
// name, in its answer's family.
func matchingRewrites(rewrites []adguardapi.RewriteEntry, spec runtime.AdGuardRewriteSpec) []adguardapi.RewriteEntry {
	found := []adguardapi.RewriteEntry{}
	for _, rewrite := range rewrites {
		if deref(rewrite.Domain) == spec.Domain && rewriteFamily(deref(rewrite.Answer)) == rewriteFamily(spec.Answer) {
			found = append(found, rewrite)
		}
	}
	return found
}

func (r *Registry) adguardDelete(ctx context.Context, spec runtime.AdGuardRewriteSpec, _ struct{}) (Result, error) {
	client := r.adguard("")
	rewrites, err := adguardRewrites(ctx, client)
	if err != nil {
		return Result{}, err
	}
	matches := matchingRewrites(rewrites, spec)
	status := runtime.AdGuardRewriteDeleteStatus{Domain: spec.Domain, Removed: true}
	if len(matches) == 0 {
		return result(false, status, "Absent", "No such record in AdGuard.", "AdGuard record was already gone."), nil
	}
	for _, match := range matches {
		if _, err := client.RewriteDeleteWithResponse(ctx, rewritePair(deref(match.Domain), deref(match.Answer))); err != nil {
			return Result{}, fmt.Errorf("delete rewrite: %w", err)
		}
	}
	return result(true, status, "Removed", "The AdGuard record was removed.", "AdGuard record removed."), nil
}

func (r *Registry) adguardInventory(ctx context.Context) ([]runtime.AdGuardRewriteRecord, error) {
	return eachConnection(ctx, r.refs(runtime.ConnectionProviderAdGuard), eachItem(ctx, func(ctx context.Context, ref string) ([]adguardapi.RewriteEntry, error) {
		rewrites, err := adguardRewrites(ctx, r.adguard(ref))
		return slices.DeleteFunc(rewrites, func(item adguardapi.RewriteEntry) bool { return deref(item.Domain) == "" || deref(item.Answer) == "" }), err
	}, func(ref string, item adguardapi.RewriteEntry) runtime.AdGuardRewriteRecord {
		return runtime.AdGuardRewriteRecord{ConnectionRef: ref, Domain: *item.Domain, Answer: *item.Answer, Enabled: rewriteEnabled(item)}
	}))
}

// adguardProbe reaches AdGuard with the connection's credential. An answer
// with a version is AdGuard's status; dns_addresses may be null, which is
// AdGuard listening on nothing yet, and says nothing about the credential.
func (r *Registry) adguardProbe(ctx context.Context, ref string) (ProbeResult, error) {
	client := r.adguard(ref)
	status, err := json200(client.StatusWithResponse(ctx))
	if err != nil {
		return ProbeResult{}, fmt.Errorf("status: %w", err)
	}
	if deref(status.Version) == "" {
		return ProbeResult{}, &ProviderError{Message: "AdGuard status has no version, so it is not AdGuard's answer", Failure: runtime.FailureClassAddress}
	}
	return ProbeResult{Detail: "AdGuard " + *status.Version, Reaches: []string{}}, nil
}
