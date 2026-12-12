package providers

import (
	"context"
	"encoding/json"
	"strings"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A domain's TLS settings as its cloudflare.zone declaration holds them: each
// one declared is read, and set only where Cloudflare holds another value, so
// applying it again sends nothing. Only these two settings are ever written,
// under Zone Settings Write.

// zoneSetting is one setting a zone's declaration holds, by Cloudflare's id for it.
type zoneSetting struct {
	id, value string
}

// zoneTLSSettings is what the declaration holds, in the order they are set.
func zoneTLSSettings(spec runtime.CloudflareZoneTLSSpec) []zoneSetting {
	held := []zoneSetting{}
	if spec.Ssl != "" {
		held = append(held, zoneSetting{"ssl", string(spec.Ssl)})
	}
	if spec.MinTLSVersion != "" {
		held = append(held, zoneSetting{"min_tls_version", string(spec.MinTLSVersion)})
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

// cloudflareZoneTLSReconcile sets each TLS setting the zone declares that Cloudflare holds otherwise.
func (r *Registry) cloudflareZoneTLSReconcile(ctx context.Context, spec runtime.CloudflareZoneTLSSpec, _ struct{}, apply bool) (Result, error) {
	held := zoneTLSSettings(spec)
	if len(held) == 0 {
		return result(false, map[string]string{}, "Reconciled", "No TLS setting is declared.", "Domain unchanged."), nil
	}
	zoneID, err := r.cloudflareZoneID(ctx, spec.Zone)
	if err != nil {
		return Result{}, err
	}
	client := r.cloudflare(runtime.ConnectionProviderCloudflareAPI, "")
	status := map[string]string{}
	changed := false
	for _, setting := range held {
		item, err := zoneSettingRead(cloudflareResult(client.ZoneSettingsGetSingleSettingWithResponse(ctx, zoneID, setting.id)))
		if err != nil {
			return Result{}, err
		}
		status[setting.id] = settingValue(item.Value)
		if status[setting.id] == setting.value {
			continue
		}
		changed = true
		if apply {
			set, err := zoneSettingRead(cloudflareResult(client.ZoneSettingsEditSingleSettingWithResponse(ctx, zoneID, setting.id, cfStringSetting{Value: setting.value})))
			if err != nil {
				return Result{}, err
			}
			status[setting.id] = settingValue(set.Value)
		}
	}
	if !changed {
		return result(false, status, "Reconciled", "Its TLS settings are as declared.", "Domain unchanged."), nil
	}
	return result(true, status, "Reconciled", "Its TLS settings were set.", "Domain's TLS settings set."), nil
}
