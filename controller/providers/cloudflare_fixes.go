package providers

import (
	"context"
	"encoding/json"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/cfapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// Two narrow writes a finding names, each read before it is made and made
// only where the read differs, so applying either again sends nothing.
//
// A cloudflare.workers_dev declaration turns one Worker's workers.dev address
// and Preview URLs off, under Workers Scripts Write; it never deploys, so the
// Worker's code and settings are not touched.
//
// A cloudflare.access_names declaration takes names off one Access
// application's destinations, under Access: Apps and Policies Write. The
// application goes back as it was read, every other field as Cloudflare
// answered it, and one left with no destination is refused, since that
// would stop it standing in front of anything.

// cfWorkersDevSwitches is what Post Worker subdomain takes: both off, sent as false.
type cfWorkersDevSwitches struct {
	Enabled         bool `json:"enabled"`
	PreviewsEnabled bool `json:"previews_enabled"`
}

// cloudflareWorkersDevClose turns the Worker's workers.dev address and Preview URLs off where either is on.
func (r *Registry) cloudflareWorkersDevClose(ctx context.Context, spec runtime.CloudflareWorkersDevSpec, _ struct{}, apply bool) (Result, error) {
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
	live, err := cloudflareOptional[cfapi.WorkersSubdomain](cloudflareResult(client.WorkerScriptGetSubdomainWithResponse(ctx, spec.AccountID, spec.Worker)))
	if err != nil {
		return Result{}, err
	}
	status := runtime.CloudflareWorkersDevStatus{Enabled: live.Enabled, PreviewsEnabled: live.PreviewsEnabled}
	if !live.Enabled && !live.PreviewsEnabled {
		return result(false, status, "Reconciled", "Its workers.dev address and Preview URLs are off.", "Worker unchanged."), nil
	}
	if apply {
		set, err := cloudflareOptional[cfapi.WorkersSubdomain](cloudflareResult(client.WorkerScriptPostSubdomainWithResponse(ctx, spec.AccountID, spec.Worker, cfWorkersDevSwitches{})))
		if err != nil {
			return Result{}, err
		}
		status = runtime.CloudflareWorkersDevStatus{Enabled: set.Enabled, PreviewsEnabled: set.PreviewsEnabled}
	}
	return result(true, status, "Reconciled", "Its workers.dev address and Preview URLs were turned off.", "Worker taken off workers.dev."), nil
}

// accessDestinationHost is the hostname one destination names, as accessDestinationHosts reads it.
func accessDestinationHost(destination map[string]any) string {
	kind, _ := destination["type"].(string)
	host, _ := destination["hostname"].(string)
	if kind == "public" {
		uri, _ := destination["uri"].(string)
		if _, after, found := strings.Cut(uri, "://"); found {
			uri = after
		}
		host, _, _ = strings.Cut(uri, "/")
	}
	return hostname(host)
}

// withoutNames is the application with every destination and self-hosted
// domain naming one of removed taken off, its domain moved to the first
// destination left, and the names its destinations hold after.
func withoutNames(app map[string]any, removed []string) (map[string]any, []string, bool) {
	gone := func(host string) bool { return slices.Contains(removed, hostname(host)) }
	changed := false
	kept := []any{}
	names := []string{}
	destinations, _ := app["destinations"].([]any)
	for _, each := range destinations {
		destination, _ := each.(map[string]any)
		if host := accessDestinationHost(destination); host != "" && gone(host) {
			changed = true
			continue
		}
		kept = append(kept, each)
		if host := accessDestinationHost(destination); host != "" && !slices.Contains(names, host) {
			names = append(names, host)
		}
	}
	out := map[string]any{}
	for key, value := range app {
		out[key] = value
	}
	if destinations != nil {
		out["destinations"] = kept
	}
	if domains, ok := app["self_hosted_domains"].([]any); ok {
		left := []any{}
		for _, each := range domains {
			if name, _ := each.(string); gone(strings.SplitN(name, "/", 2)[0]) {
				changed = true
				continue
			}
			left = append(left, each)
		}
		out["self_hosted_domains"] = left
	}
	if domain, _ := app["domain"].(string); domain != "" && gone(strings.SplitN(domain, "/", 2)[0]) {
		changed = true
		out["domain"] = ""
		if len(names) > 0 {
			out["domain"] = names[0]
		}
	}
	return out, names, changed
}

// cloudflareAccessNamesRemove takes the declared names off the application where it still names one.
func (r *Registry) cloudflareAccessNamesRemove(ctx context.Context, spec runtime.CloudflareAccessNamesSpec, _ struct{}, apply bool) (Result, error) {
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
	raw, err := cloudflareResult(client.AccessApplicationsGetAnAccessApplicationWithResponse(ctx, spec.AccountID, spec.AppID))
	if err != nil {
		return Result{}, err
	}
	app := map[string]any{}
	if err := json.Unmarshal(raw, &app); err != nil {
		return Result{}, &ProviderError{Message: "cloudflare answered an Access application HQ cannot read", Err: err}
	}
	removed := make([]string, 0, len(spec.Removed))
	for _, name := range spec.Removed {
		removed = append(removed, hostname(name))
	}
	updated, names, changed := withoutNames(app, removed)
	status := runtime.CloudflareAccessNamesStatus{Names: names}
	if !changed {
		return result(false, status, "Reconciled", "The application names none of them.", "Access application unchanged."), nil
	}
	if len(names) == 0 {
		return Result{}, &ProviderError{Message: "removing those names would leave the Access application in front of nothing; delete it in Cloudflare instead"}
	}
	if apply {
		if _, err := cloudflareResult(client.AccessApplicationsUpdateAnAccessApplicationWithResponse(ctx, spec.AccountID, spec.AppID, updated)); err != nil {
			return Result{}, err
		}
	}
	return result(true, status, "Reconciled", "The names were taken off the application.", "Access application names removed."), nil
}
