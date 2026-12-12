package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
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
// what its installations grant. A token refused its details (one without API
// Tokens Read) is what its verification says, with its grants nil: not read,
// which HQ never takes for granted nothing. So is one whose details name no
// policy: Cloudflare creates no token without one, so an answer listing none
// withheld them (the spec leaves policies optional).
func (r *Registry) cloudflareToken(ctx context.Context, provider runtime.ConnectionProvider, ref string) (cloudflareTokenRead, error) {
	held, _, _ := r.cloudflareDoer(provider, ref)
	client := r.cloudflare(provider, ref)
	verification, err := cloudflareResult(client.UserAPITokensVerifyTokenWithResponse(ctx))
	if err != nil {
		return cloudflareTokenRead{}, err
	}
	verified, err := cloudflareDecode[struct {
		ID     string `json:"id"`
		Status string `json:"status"`
	}](verification, "token verification")
	if err != nil {
		return cloudflareTokenRead{}, err
	}
	read := cloudflareTokenRead{held: held, id: verified.ID, status: verified.Status}
	details, err := cloudflareResult(client.UserAPITokensTokenDetailsWithResponse(ctx, verified.ID))
	var refused *ProviderError
	if errors.As(err, &refused) && refused.Failure == runtime.FailureClassPermission {
		return read, nil
	}
	if err != nil {
		return cloudflareTokenRead{}, err
	}
	token, err := cloudflareDecode[cfapi.IamTokenBase](details, "token details")
	if err != nil {
		return cloudflareTokenRead{}, err
	}
	read.status = cmp.Or(string(token.Status), read.status)
	if len(token.Policies) == 0 {
		return read, nil
	}
	granted, err := cloudflareGranted(token.Policies)
	// Read, a token whose policies grant HQ nothing is an empty list, never nil (null).
	read.granted = append([]string{}, granted...)
	return read, err
}

// cloudflareTokenRead is one credential's token as read: its grants nil, sent
// as null, when Token Details was refused.
type cloudflareTokenRead struct {
	held, id, status string
	granted          []string
}

// cloudflareAPIToken is the account credential's own token.
func (r *Registry) cloudflareAPIToken(ctx context.Context) ([]any, error) {
	found := []any{}
	for _, ref := range r.cloudflareAPIRefs() {
		token, err := r.cloudflareToken(ctx, runtime.ConnectionProviderCloudflareAPI, ref)
		if err != nil {
			return nil, err
		}
		found = append(found, runtime.CloudflareAPITokenRecord{ConnectionRef: token.held, ID: token.id, Status: token.status, Granted: token.granted})
	}
	return found, nil
}

// cloudflareDNSToken is the DNS credential's own token.
func (r *Registry) cloudflareDNSToken(ctx context.Context) ([]any, error) {
	found := []any{}
	for _, ref := range r.refs(runtime.ConnectionProviderCloudflareDNS) {
		token, err := r.cloudflareToken(ctx, runtime.ConnectionProviderCloudflareDNS, ref)
		if err != nil {
			return nil, err
		}
		found = append(found, runtime.CloudflareDNSTokenRecord{ConnectionRef: token.held, ID: token.id, Status: token.status, Granted: token.granted})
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
