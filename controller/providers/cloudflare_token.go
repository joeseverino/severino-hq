package providers

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"github.com/joeseverino/severino-hq/controller/providers/cfapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The resource prefixes a token's policy grants on, each naming the level its
// permission groups are granted at.
const (
	cloudflareUserResource    = "com.cloudflare.api.user."
	cloudflareZoneResource    = "com.cloudflare.api.account.zone."
	cloudflareAccountResource = "com.cloudflare.api.account."
)

// cloudflareToken is the token one credential of provider holds, read
// through itself: its id from its verification (Verify Token), then its
// policies from Token Details, which needs API Tokens Read
// (https://developers.cloudflare.com/api/resources/user/subresources/tokens/methods/get/).
// HQ judges the credential by what they grant, as it judges a GitHub App by
// what its installations grant.
func (r *Registry) cloudflareToken(ctx context.Context, provider runtime.ConnectionProvider, ref string) (string, cfapi.IamTokenBase, error) {
	held, _, _ := r.cloudflareDoer(provider, ref)
	client := r.cloudflare(provider, ref)
	verification, err := cloudflareResult(client.UserAPITokensVerifyTokenWithResponse(ctx))
	if err != nil {
		return held, cfapi.IamTokenBase{}, err
	}
	verified, err := cloudflareDecode[struct {
		ID string `json:"id"`
	}](verification, "token verification")
	if err != nil {
		return held, cfapi.IamTokenBase{}, err
	}
	details, err := cloudflareResult(client.UserAPITokensTokenDetailsWithResponse(ctx, verified.ID))
	if err != nil {
		return held, cfapi.IamTokenBase{}, err
	}
	token, err := cloudflareDecode[cfapi.IamTokenBase](details, "token details")
	return held, token, err
}

// cloudflareAPIToken is the account credential's own token.
func (r *Registry) cloudflareAPIToken(ctx context.Context) ([]any, error) {
	found := []any{}
	for _, ref := range r.cloudflareAPIRefs() {
		held, token, err := r.cloudflareToken(ctx, runtime.ConnectionProviderCloudflareAPI, ref)
		if err != nil {
			return nil, err
		}
		granted, err := cloudflareGranted(token.Policies)
		if err != nil {
			return nil, err
		}
		found = append(found, runtime.CloudflareAPITokenRecord{ConnectionRef: held, ID: token.ID, Status: string(token.Status), Granted: granted})
	}
	return found, nil
}

// cloudflareDNSToken is the DNS credential's own token.
func (r *Registry) cloudflareDNSToken(ctx context.Context) ([]any, error) {
	found := []any{}
	for _, ref := range r.refs(runtime.ConnectionProviderCloudflareDNS) {
		held, token, err := r.cloudflareToken(ctx, runtime.ConnectionProviderCloudflareDNS, ref)
		if err != nil {
			return nil, err
		}
		granted, err := cloudflareGranted(token.Policies)
		if err != nil {
			return nil, err
		}
		found = append(found, runtime.CloudflareDNSTokenRecord{ConnectionRef: held, ID: token.ID, Status: string(token.Status), Granted: granted})
	}
	return found, nil
}

// cloudflareGranted is each permission group the allow policies grant and no
// deny policy takes back, as "<name> (<level>)", the way HQ's permission
// table names it to the API. The level is the resource a policy grants on: a
// user, a zone, or an account, whose zones a nested resource names.
func cloudflareGranted(policies cfapi.IamTokenPolicies) ([]string, error) {
	allowed, denied := []string{}, map[string]bool{}
	for _, policy := range policies {
		raw, err := policy.Resources.MarshalJSON()
		if err != nil {
			return nil, err
		}
		resources, err := cloudflareDecode[map[string]json.RawMessage](raw, "token policy's resources")
		if err != nil {
			return nil, err
		}
		for key, value := range resources {
			level := cloudflareLevel(key, value)
			if level == "" {
				continue
			}
			for _, group := range policy.PermissionGroups {
				name := fmt.Sprintf("%s (%s)", group.Name, level)
				if policy.Effect == cfapi.Deny {
					denied[name] = true
				} else {
					allowed = append(allowed, name)
				}
			}
		}
	}
	allowed = slices.DeleteFunc(allowed, func(name string) bool { return denied[name] })
	return slices.Compact(slices.Sorted(slices.Values(allowed))), nil
}

// cloudflareLevel is the level a policy resource grants at, or "" for one HQ
// asks nothing of.
func cloudflareLevel(key string, value json.RawMessage) string {
	switch {
	case strings.HasPrefix(key, cloudflareUserResource):
		return "user"
	case strings.HasPrefix(key, cloudflareZoneResource):
		return "zone"
	case strings.HasPrefix(key, cloudflareAccountResource) && strings.HasPrefix(strings.TrimSpace(string(value)), "{"):
		return "zone"
	case strings.HasPrefix(key, cloudflareAccountResource):
		return "account"
	}
	return ""
}
