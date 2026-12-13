package providers

import (
	"encoding/json"
	"net/http"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A zone's reconcile raises only the TLS settings it declares that Cloudflare
// holds weaker, each to the declared value, never lowers one held stronger,
// and sends nothing on a plan.
func TestZoneReconcileRaisesOnlyTheDeclaredSettingsHeldWeaker(t *testing.T) {
	cases := []struct {
		name    string
		spec    runtime.CloudflareZoneTLSSpec
		apply   bool
		changed bool
		sent    map[string]string
	}{
		{"nothing declared reads nothing", runtime.CloudflareZoneTLSSpec{Zone: "z000.example"}, true, false, map[string]string{}},
		{"a lower minimum is raised", runtime.CloudflareZoneTLSSpec{Zone: "z000.example", MinTLSVersion: "1.2"}, true, true, map[string]string{"min_tls_version": "1.2"}},
		{"a stronger mode at Cloudflare is kept", runtime.CloudflareZoneTLSSpec{Zone: "z000.example", Ssl: "full", MinTLSVersion: "1.0"}, true, false, map[string]string{}},
		{"full_strict reads as strict", runtime.CloudflareZoneTLSSpec{Zone: "z000.example", Ssl: "strict"}, true, false, map[string]string{}},
		{"a plan sends nothing", runtime.CloudflareZoneTLSSpec{Zone: "z000.example", Ssl: "strict", MinTLSVersion: "1.3"}, false, true, map[string]string{}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			sent := map[string]string{}
			edit := func(id string) http.HandlerFunc {
				return func(w http.ResponseWriter, r *http.Request) {
					var body cfStringSetting
					_ = json.NewDecoder(r.Body).Decode(&body)
					sent[id] = body.Value
					writeJSON(w, http.StatusOK, map[string]any{"success": true, "errors": []any{}, "result": map[string]any{"id": id, "value": body.Value}})
				}
			}
			r, fake := newCloudflare(t, map[string]http.HandlerFunc{
				"GET /zones":                                    answer([]any{zone(0)}),
				"GET /zones/zone000/settings/ssl":               answer(map[string]any{"id": "ssl", "value": "full_strict"}),
				"GET /zones/zone000/settings/min_tls_version":   answer(map[string]any{"id": "min_tls_version", "value": "1.0"}),
				"PATCH /zones/zone000/settings/ssl":             edit("ssl"),
				"PATCH /zones/zone000/settings/min_tls_version": edit("min_tls_version"),
			})
			res, err := r.cloudflareZoneTLSReconcile(t.Context(), c.spec, struct{}{}, c.apply)
			if err != nil || res.Changed != c.changed {
				t.Fatalf("%v %+v", err, res)
			}
			if len(sent) != len(c.sent) {
				t.Fatalf("sent %v, want %v", sent, c.sent)
			}
			for id, value := range c.sent {
				if sent[id] != value {
					t.Errorf("%s set to %q, want %q", id, sent[id], value)
				}
			}
			if len(c.spec.Ssl)+len(c.spec.MinTLSVersion) == 0 && fake.count("GET", "/zones") != 0 {
				t.Errorf("a zone with nothing declared was read")
			}
		})
	}
}
