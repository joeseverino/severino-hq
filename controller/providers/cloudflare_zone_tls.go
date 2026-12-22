package providers

import (
	"context"
	"encoding/json"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A domain's TLS settings as its cloudflare.zone_tls declaration holds them:
// each one declared is a floor, read and raised only where Cloudflare holds a
// weaker value, so applying it again sends nothing and a setting raised at
// Cloudflare since is never lowered. Only these two settings are ever
// written, under Zone Settings Write.

// zoneSetting is one setting a zone's declaration holds, by Cloudflare's id
// for it, with the values it takes weakest first and where its status keeps
// what Cloudflare holds.
type zoneSetting struct {
	id, value string
	order     []string
	live      *string
}

// zoneTLSSettings is what the declaration holds, in the order they are set.
func zoneTLSSettings(spec runtime.CloudflareZoneTLSSpec, status *runtime.CloudflareZoneTLSStatus) []zoneSetting {
	held := []zoneSetting{}
	if spec.Ssl != "" {
		held = append(held, zoneSetting{"ssl", string(spec.Ssl), []string{"off", "flexible", "full", "strict"}, &status.Ssl})
	}
	if spec.MinTLSVersion != "" {
		held = append(held, zoneSetting{"min_tls_version", string(spec.MinTLSVersion), []string{"1.0", "1.1", "1.2", "1.3"}, &status.MinTLSVersion})
	}
	return held
}

// settingValue is a setting's value in the spelling the declaration uses:
// Cloudflare may answer strict as full_strict.
func settingValue(value string) string {
	if value == "full_strict" {
		return "strict"
	}
	return strings.TrimSpace(value)
}

// zoneSettingRead is the setting a read or an edit answered with.
func zoneSettingRead(raw json.RawMessage, err error) (cfStringSetting, error) {
	if err != nil {
		return cfStringSetting{}, err
	}
	return cloudflareDecode[cfStringSetting](raw, "zone setting")
}

// cloudflareZoneTLSReconcile raises each TLS setting the zone declares that Cloudflare holds weaker.
func (r *Registry) cloudflareZoneTLSReconcile(ctx context.Context, spec runtime.CloudflareZoneTLSSpec, _ struct{}, apply bool) (Result, error) {
	status := runtime.CloudflareZoneTLSStatus{}
	held := zoneTLSSettings(spec, &status)
	if len(held) == 0 {
		return result(false, status, "Reconciled", "No TLS setting is declared.", "Domain unchanged."), nil
	}
	zoneID, err := r.cloudflareZoneID(ctx, spec.Zone)
	if err != nil {
		return Result{}, err
	}
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
	changed := false
	for _, setting := range held {
		item, err := zoneSettingRead(cloudflareResult(client.ZoneSettingsGetSingleSettingWithResponse(ctx, zoneID, setting.id)))
		if err != nil {
			return Result{}, err
		}
		*setting.live = settingValue(item.Value)
		live := slices.Index(setting.order, *setting.live)
		if live < 0 {
			return Result{}, &ProviderError{Message: "cloudflare holds a " + setting.id + " of " + *setting.live + ", which HQ cannot rank against the declared one"}
		}
		if live >= slices.Index(setting.order, setting.value) {
			continue
		}
		changed = true
		if apply {
			set, err := zoneSettingRead(cloudflareResult(client.ZoneSettingsEditSingleSettingWithResponse(ctx, zoneID, setting.id, cfStringSetting{Value: setting.value})))
			if err != nil {
				return Result{}, err
			}
			*setting.live = settingValue(set.Value)
		}
	}
	if !changed {
		return result(false, status, "Reconciled", "Its TLS settings are as strong as declared.", "Domain unchanged."), nil
	}
	return result(true, status, "Reconciled", "Its TLS settings were set.", "Domain's TLS settings set."), nil
}
