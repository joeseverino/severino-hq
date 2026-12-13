package providers

import (
	"encoding/json"
	"io"
	"net/http"
	"reflect"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A Worker on workers.dev is taken off it with both switches sent false, and
// one already off is sent nothing.
func TestWorkersDevCloseSendsBothSwitchesOffOnce(t *testing.T) {
	const path = "/accounts/acct/workers/scripts/example-worker/subdomain"
	for _, on := range []bool{true, false} {
		var sent map[string]any
		r, fake := newCloudflare(t, map[string]http.HandlerFunc{
			"GET " + path: answer(map[string]any{"enabled": on, "previews_enabled": on}),
			"POST " + path: func(w http.ResponseWriter, req *http.Request) {
				_ = json.NewDecoder(req.Body).Decode(&sent)
				answer(map[string]any{"enabled": false, "previews_enabled": false})(w, req)
			},
		})
		res, err := r.cloudflareWorkersDevClose(t.Context(), runtime.CloudflareWorkersDevSpec{AccountID: "acct", Worker: "example-worker"}, struct{}{}, true)
		if err != nil || res.Changed != on {
			t.Fatalf("on=%v: %v %+v", on, err, res)
		}
		if got := fake.count("POST", path); got != btoi(on) {
			t.Fatalf("on=%v: posted %d times", on, got)
		}
		if on && !reflect.DeepEqual(sent, map[string]any{"enabled": false, "previews_enabled": false}) {
			t.Errorf("sent %v", sent)
		}
	}
}

// An Access application loses only the names declared, keeps every other
// field as read and its policies as links to them, moves its domain to the
// first public destination left as written, and is refused where nothing
// would be left behind it. The application is Get an Access application's
// answer as its schema gives it (access_app_response).
func TestAccessNamesRemoveTakesOffOnlyTheNamesDeclared(t *testing.T) {
	const path = "/accounts/acct/access/apps/app1"
	app := map[string]any{
		"id": "app1", "aud": "example-aud", "created_at": "2014-01-01T05:20:00.12345Z", "updated_at": "2014-01-01T05:20:00.12345Z",
		"name": "Example", "type": "self_hosted", "domain": "gone.example.com",
		"self_hosted_domains": []any{"gone.example.com", "kept.example.com/admin"},
		"destinations": []any{
			map[string]any{"type": "public", "uri": "gone.example.com"},
			map[string]any{"type": "private", "hostname": "private.example.com", "cidr": "192.0.2.0/24"},
			map[string]any{"type": "public", "uri": "kept.example.com/admin"},
		},
		"policies": []any{
			map[string]any{
				"id": "policy1", "precedence": 1, "name": "Allow", "decision": "allow", "account_id": "acct",
				"include":    []any{map[string]any{"email": map[string]any{"email": "test@example.com"}}},
				"created_at": "2014-01-01T05:20:00.12345Z", "updated_at": "2014-01-01T05:20:00.12345Z",
			},
		},
		"session_duration": "24h",
	}
	cases := []struct {
		name    string
		removed []string
		changed bool
		err     bool
	}{
		{"a named destination goes", []string{"Gone.Example.com"}, true, false},
		{"a name it does not hold changes nothing", []string{"other.example.com"}, false, false},
		{"leaving nothing is refused", []string{"gone.example.com", "kept.example.com"}, false, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var put map[string]any
			r, fake := newCloudflare(t, map[string]http.HandlerFunc{
				"GET " + path: answer(app),
				"PUT " + path: func(w http.ResponseWriter, req *http.Request) {
					body, _ := io.ReadAll(req.Body)
					_ = json.Unmarshal(body, &put)
					answer(put)(w, req)
				},
			})
			res, err := r.cloudflareAccessNamesRemove(t.Context(), runtime.CloudflareAccessNamesSpec{AccountID: "acct", AppID: "app1", Removed: c.removed}, struct{}{}, true)
			if (err != nil) != c.err || res.Changed != c.changed {
				t.Fatalf("%v %+v", err, res)
			}
			if got := fake.count("PUT", path); got != btoi(c.changed) {
				t.Fatalf("put %d times", got)
			}
			if !c.changed {
				return
			}
			if put["domain"] != "kept.example.com/admin" || put["session_duration"] != "24h" || put["name"] != "Example" {
				t.Errorf("sent %v", put)
			}
			for _, field := range []string{"id", "aud", "created_at", "updated_at"} {
				if _, sent := put[field]; sent {
					t.Errorf("sent %s, which Update does not take", field)
				}
			}
			if got := put["policies"]; !reflect.DeepEqual(got, []any{map[string]any{"id": "policy1", "precedence": float64(1)}}) {
				t.Errorf("policies %v", got)
			}
			if got := put["self_hosted_domains"]; !reflect.DeepEqual(got, []any{"kept.example.com/admin"}) {
				t.Errorf("self-hosted domains %v", got)
			}
			if got := len(put["destinations"].([]any)); got != 2 {
				t.Errorf("%d destinations left", got)
			}
		})
	}
}
