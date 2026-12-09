package providers

import (
	"errors"
	"net/http"
	"slices"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// tokenPolicy is one policy as Token Details answers it in Cloudflare's spec
// (iam_policy_with_permission_groups_and_resources).
func tokenPolicy(effect string, resources map[string]any, groups ...string) map[string]any {
	named := []any{}
	for _, group := range groups {
		named = append(named, map[string]any{"id": "group-" + group, "name": group})
	}
	return map[string]any{"id": "policy-" + effect, "effect": effect, "resources": resources, "permission_groups": named}
}

// A token's own policies, read for the id its verification gives, are what
// it grants at each level its resources name: an account, the zones an
// account's nested resource names, a zone, or the user; a deny takes a grant back.
func TestATokenGrantsWhatItsPoliciesAllowAtTheirLevel(t *testing.T) {
	r, _ := newCloudflare(t, map[string]http.HandlerFunc{
		"GET /user/tokens/verify": answer(map[string]any{"id": "tok-1", "status": "active"}),
		"GET /user/tokens/tok-1": answer(map[string]any{
			"id":     "tok-1",
			"name":   "hq-observer",
			"status": "active",
			"policies": []any{
				tokenPolicy("allow", map[string]any{"com.cloudflare.api.account.acct": "*"}, "D1 Write"),
				tokenPolicy("allow", map[string]any{"com.cloudflare.api.account.acct": map[string]any{"com.cloudflare.api.account.zone.*": "*"}}, "Zone Read", "DNS Write"),
				tokenPolicy("allow", map[string]any{"com.cloudflare.api.user.user-1": "*"}, "API Tokens Read"),
				tokenPolicy("deny", map[string]any{"com.cloudflare.api.account.zone.22b1de5f1c0e4b3ea97bb1e963b06a43": "*"}, "DNS Write"),
			},
		}),
	})
	records, err := r.readers[string(runtime.ResourceKindCloudflareAPIToken)](t.Context())
	if err != nil || len(records) != 1 {
		t.Fatalf("%v %+v", err, records)
	}
	record := records[0].(runtime.CloudflareAPITokenRecord)
	want := []string{"API Tokens Read (user)", "D1 Write (account)", "Zone Read (zone)"}
	if record.ConnectionRef != "example-api" || record.ID != "tok-1" || record.Status != "active" || !slices.Equal(record.Granted, want) {
		t.Errorf("%+v", record)
	}
	dns, err := r.readers[string(runtime.ResourceKindCloudflareDNSToken)](t.Context())
	if err != nil || len(dns) != 1 || dns[0].(runtime.CloudflareDNSTokenRecord).ConnectionRef != "example-dns" {
		t.Fatalf("%v %+v", err, dns)
	}
}

// A token without API Tokens Read is refused its details: a permission it
// lacks, never a dead credential, since it still verifies.
func TestATokenThatCannotReadItselfLacksAPermission(t *testing.T) {
	r, _ := newCloudflare(t, map[string]http.HandlerFunc{
		"GET /user/tokens/verify": answer(map[string]any{"id": "tok-1", "status": "active"}),
		"GET /user/tokens/tok-1":  refusing(http.StatusForbidden, 9109, "Unauthorized to access requested resource"),
	})
	_, err := r.readers[string(runtime.ResourceKindCloudflareAPIToken)](t.Context())
	var refused *ProviderError
	if !errors.As(err, &refused) || refused.Failure != runtime.FailureClassPermission {
		t.Fatalf("%v", err)
	}
}
