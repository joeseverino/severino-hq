package providers

import (
	"encoding/json"
	"net/http"
	"slices"
	"strings"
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
	records, err := r.cloudflareAPIToken(t.Context())
	if err != nil || len(records) != 1 {
		t.Fatalf("%v %+v", err, records)
	}
	record := records[0].(runtime.CloudflareAPITokenRecord)
	want := []string{"API Tokens Read (user)", "D1 Write (account)", "Zone Read (zone)"}
	if record.ConnectionRef != "example-api" || record.ID != "tok-1" || record.Status != "active" || !slices.Equal(record.Granted, want) {
		t.Errorf("%+v", record)
	}
	dns, err := r.cloudflareDNSToken(t.Context())
	if err != nil || len(dns) != 1 || dns[0].(runtime.CloudflareDNSTokenRecord).ConnectionRef != "example-dns" {
		t.Fatalf("%v %+v", err, dns)
	}
}

// A token whose details HQ did not get, refused them (one without API Tokens
// Read) or answered without a policy, still verifies: it is its id and status
// with its grants not read (null), never an empty grant; one whose policies
// grant nothing HQ asks of is an empty list.
func TestATokenThatCannotReadItselfIsItsVerificationAlone(t *testing.T) {
	// Token Details as the spec's result lists it, with no policies, which it leaves optional.
	withheld := answer(map[string]any{
		"id":           "tok-1",
		"name":         "hq",
		"status":       "active",
		"issued_on":    "2026-11-02T15:04:05Z",
		"modified_on":  "2026-12-01T09:00:00Z",
		"last_used_on": "2026-12-12T14:20:00Z",
		"condition":    map[string]any{"request_ip": map[string]any{"in": []any{"192.0.2.0/24"}}},
	})
	for name, details := range map[string]http.HandlerFunc{
		"refused":  refusing(http.StatusForbidden, 9109, "Unauthorized to access requested resource"),
		"withheld": withheld,
	} {
		r, _ := newCloudflare(t, map[string]http.HandlerFunc{
			"GET /user/tokens/verify": answer(map[string]any{"id": "tok-1", "status": "active"}),
			"GET /user/tokens/tok-1":  details,
		})
		records, err := r.cloudflareAPIToken(t.Context())
		if err != nil || len(records) != 1 {
			t.Fatalf("%s: %v %+v", name, err, records)
		}
		encoded, _ := json.Marshal(records[0])
		if want := `{"connection_ref":"example-api","granted":null,"id":"tok-1","status":"active"}`; string(encoded) != want {
			t.Errorf("%s: %s, want %s", name, encoded, want)
		}
	}
	r, _ := newCloudflare(t, map[string]http.HandlerFunc{
		"GET /user/tokens/verify": answer(map[string]any{"id": "tok-1", "status": "active"}),
		"GET /user/tokens/tok-1": answer(map[string]any{"id": "tok-1", "status": "active", "policies": []any{
			tokenPolicy("allow", map[string]any{"com.cloudflare.edge.r2.bucket.acct_default_example": "*"}, "Workers R2 Storage Bucket Item Read"),
		}}),
	})
	records, err := r.cloudflareAPIToken(t.Context())
	if encoded, _ := json.Marshal(records); err != nil || !strings.Contains(string(encoded), `"granted":[]`) {
		t.Errorf("%v %s", err, encoded)
	}
}

// A refusal of the token's details that is not a missing permission fails the reading.
func TestATokenWhoseDetailsFailOtherwiseIsNotRead(t *testing.T) {
	r, _ := newCloudflare(t, map[string]http.HandlerFunc{
		"GET /user/tokens/verify": answer(map[string]any{"id": "tok-1", "status": "active"}),
		"GET /user/tokens/tok-1":  refusing(http.StatusInternalServerError, 10000, "Internal error"),
	})
	if _, err := r.cloudflareAPIToken(t.Context()); err == nil {
		t.Fatal("a failed Token Details read as a token")
	}
}
