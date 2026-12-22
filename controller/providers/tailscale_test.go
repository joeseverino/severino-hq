package providers

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// tailnetAnswer is one canned answer of the fake Tailscale API.
type tailnetAnswer struct {
	status int    // 0 is 200
	body   string // raw JSON; empty is an empty body
	etag   string
	// then replaces answers once this one was given, as a write changes later reads.
	then map[string]tailnetAnswer
}

// tailnetSeen is one request the fake API received.
type tailnetSeen struct {
	method, path, ifMatch, body string
}

// tailnetAPIServer is Tailscale's API over real HTTP: answers keyed by
// "METHOD /path?query" under /api/v2, every request recorded.
type tailnetAPIServer struct {
	mu      sync.Mutex
	answers map[string]tailnetAnswer
	seen    []tailnetSeen
	server  *httptest.Server
}

func newTailnetAPI(t *testing.T, answers map[string]tailnetAnswer) *tailnetAPIServer {
	t.Helper()
	api := &tailnetAPIServer{answers: map[string]tailnetAnswer{"POST /oauth/token": {body: `{"access_token":"ts-token"}`}}}
	maps.Copy(api.answers, answers)
	api.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		path := strings.TrimPrefix(r.URL.RequestURI(), "/api/v2")
		key := r.Method + " " + path
		api.mu.Lock()
		api.seen = append(api.seen, tailnetSeen{method: r.Method, path: path, ifMatch: r.Header.Get("If-Match"), body: string(body)})
		answer, ok := api.answers[key]
		maps.Copy(api.answers, answer.then)
		api.mu.Unlock()
		if !ok {
			answer = tailnetAnswer{status: http.StatusNotFound, body: `{"message":"not found"}`}
		}
		if answer.etag != "" {
			w.Header().Set("ETag", answer.etag)
		}
		w.Header().Set("Content-Type", "application/json")
		if answer.status != 0 {
			w.WriteHeader(answer.status)
		}
		_, _ = io.WriteString(w, answer.body)
	}))
	t.Cleanup(api.server.Close)
	return api
}

func (api *tailnetAPIServer) answer(key string, answer tailnetAnswer) {
	api.mu.Lock()
	defer api.mu.Unlock()
	api.answers[key] = answer
}

// requests is what was sent, as "METHOD /path", in order.
func (api *tailnetAPIServer) requests() []string {
	api.mu.Lock()
	defer api.mu.Unlock()
	out := []string{}
	for _, seen := range api.seen {
		out = append(out, seen.method+" "+seen.path)
	}
	return out
}

func (api *tailnetAPIServer) sent(key string) (tailnetSeen, bool) {
	api.mu.Lock()
	defer api.mu.Unlock()
	for _, seen := range api.seen {
		if seen.method+" "+seen.path == key {
			return seen, true
		}
	}
	return tailnetSeen{}, false
}

// tailnetRegistry is a registry whose tailscale connection points at api,
// through the real HTTP transport.
func tailnetRegistry(t *testing.T, api *tailnetAPIServer) *Registry {
	t.Helper()
	client, err := runtime.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	r := New(runtime.Environment{}, supplied(oauthConnection(runtime.ConnectionProviderTailscale, "example-tailnet", "client-id", "client-secret")), client)
	r.TailnetURL = api.server.URL + "/api/v2"
	return r
}

// lentTailnet is what root read of the tailnet daemon, for a pass.
func lentTailnet(t *testing.T) string {
	t.Helper()
	return heldDocument(t, runtime.ResourceKindTailscaleDevice, `{"refused": "", "records": [
	{"name": "this-node", "node_id": "nSELF", "online": true, "self": true},
	{"name": "an-edge", "node_id": "nEDGE", "online": true, "addresses": ["192.0.2.2"], "key_expires": "2026-11-04T00:00:00Z", "user": "", "tags": ["tag:server"]},
	{"name": "a-server", "node_id": "nSERV", "online": true, "advertised_routes": ["0.0.0.0/0", "::/0"], "enabled_routes": ["0.0.0.0/0", "::/0"]},
	{"name": "a-phone", "node_id": "nPHONE", "dns_name": "a-phone.example.ts.net", "user": "owner@example.com", "tags": []},
	{"name": "a-phone", "node_id": "nTWIN", "dns_name": "a-phone-1.example.ts.net", "addresses": ["192.0.2.9"]}
]}`)
}

func withLedger() (context.Context, *refusals) {
	ledger := &refusals{}
	return context.WithValue(context.Background(), refusalKey{}, ledger), ledger
}

func TestTailnetTokenIsExchangedOncePerSweep(t *testing.T) {
	api := newTailnetAPI(t, nil)
	r := tailnetRegistry(t, api)
	sweep, done := r.BeginSnapshot(t.Context())
	defer done()
	for range 2 {
		if token, err := r.tailnetToken(sweep, "example-tailnet"); err != nil || token != "ts-token" {
			t.Fatalf("%q %v", token, err)
		}
	}
	if got := api.requests(); !reflect.DeepEqual(got, []string{"POST /oauth/token"}) {
		t.Fatalf("%v", got)
	}
}

func TestTailnetRefusalsAreClassified(t *testing.T) {
	cases := []struct {
		name    string
		key     string
		status  int
		failure runtime.FailureClass
		refusal runtime.Refusal
		scope   string
	}{
		{"token refused", "POST /oauth/token", 401, runtime.FailureClassCredential, runtime.RefusalCredential, "OAuth client"},
		{"scope missing", "GET /tailnet/-/devices?fields=all", 403, runtime.FailureClassPermission, runtime.RefusalPermission, "devices:core:read"},
		{"endpoint hidden", "GET /tailnet/-/devices?fields=all", 404, runtime.FailureClassPermission, runtime.RefusalPermission, "devices:core:read"},
		{"token rejected", "GET /tailnet/-/devices?fields=all", 401, runtime.FailureClassCredential, runtime.RefusalCredential, ""},
		{"server error", "GET /tailnet/-/devices?fields=all", 500, runtime.FailureClassUnclassified, runtime.RefusalUnclassified, ""},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			api := newTailnetAPI(t, map[string]tailnetAnswer{c.key: {status: c.status, body: `{"message":"no"}`}})
			r := tailnetRegistry(t, api)
			_, err := r.tailscaleDeviceInventory(t.Context())
			failure, refusal, reason := runtime.Classify(err)
			if failure != c.failure || refusal != c.refusal || !strings.Contains(err.Error(), c.scope) {
				t.Fatalf("%v: %q %q", err, failure, refusal)
			}
			if refusal == runtime.RefusalCredential && reason == "" {
				t.Error("a refused credential says why")
			}
		})
	}
}

func TestTailnetDeviceReconcile(t *testing.T) {
	spec := func(name string, disabled bool) Object {
		return Object{"name": name, "key_expiry_disabled": disabled, "connection_ref": "example-tailnet"}
	}
	cases := []struct {
		name     string
		spec     Object
		apply    bool
		answer   tailnetAnswer
		changed  bool
		wantBody string
		failure  runtime.FailureClass
		// refused is what a refusal that reaches no device must name.
		refused []string
	}{
		{name: "already as declared", spec: spec("a-server", true), apply: true},
		{name: "plan", spec: spec("an-edge", true), changed: true},
		{name: "apply", spec: spec("an-edge", true), apply: true, answer: tailnetAnswer{body: `{}`}, changed: true, wantBody: `{"keyExpiryDisabled":true}`},
		{name: "scope missing", spec: spec("an-edge", true), apply: true, answer: tailnetAnswer{status: 403}, failure: runtime.FailureClassPermission},
		{name: "unknown device", spec: spec("nowhere", true), apply: true, failure: runtime.FailureClassUnclassified, refused: []string{"nowhere"}},
		{name: "a name two devices share", spec: spec("a-phone", false), apply: true, failure: runtime.FailureClassUnclassified,
			refused: []string{"a-phone.example.ts.net", "a-phone-1.example.ts.net"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			api := newTailnetAPI(t, map[string]tailnetAnswer{"POST /device/nEDGE/key": c.answer})
			r := tailnetRegistry(t, api)
			r.Env.Held = lentTailnet(t)
			res, err := r.runAction(t.Context(), runtime.ResourceKindTailscaleDevice, "reconcile", c.spec, nil, c.apply)
			if c.failure != "" || c.refused != nil {
				if failure, _, _ := runtime.Classify(err); err == nil || failure != c.failure {
					t.Fatalf("%v %q", err, failure)
				}
				for _, named := range c.refused {
					if !strings.Contains(err.Error(), named) || len(api.requests()) != 0 {
						t.Fatalf("a refusal that names %s and asks the API nothing: %v %v", named, err, api.requests())
					}
				}
				return
			}
			if err != nil || res.Changed != c.changed {
				t.Fatalf("%v %#v", err, res)
			}
			seen, wrote := api.sent("POST /device/nEDGE/key")
			if wrote != (c.wantBody != "") || (wrote && seen.body != c.wantBody) {
				t.Fatalf("write %v %q", wrote, seen.body)
			}
		})
	}
}

func TestTailscaleApproveRoutes(t *testing.T) {
	routes := "GET /device/nEDGE/routes"
	cases := []struct {
		name    string
		read    tailnetAnswer
		apply   bool
		changed bool
		posted  string
		failure runtime.FailureClass
	}{
		{name: "nothing pending", read: tailnetAnswer{body: `{"advertisedRoutes":["10.0.0.0/24"],"enabledRoutes":["10.0.0.0/24"]}`}, apply: true},
		{name: "plan", read: tailnetAnswer{body: `{"advertisedRoutes":["10.0.0.0/24"],"enabledRoutes":[]}`}, changed: true},
		{name: "apply", read: tailnetAnswer{body: `{"advertisedRoutes":["10.0.1.0/24","10.0.0.0/24"],"enabledRoutes":[]}`}, apply: true, changed: true, posted: `{"routes":["10.0.0.0/24","10.0.1.0/24"]}`},
		{name: "read refused", read: tailnetAnswer{status: 403}, failure: runtime.FailureClassPermission},
		{name: "malformed routes", read: tailnetAnswer{body: `{"advertisedRoutes":"10.0.0.0/24"}`}, failure: runtime.FailureClassUnclassified},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			api := newTailnetAPI(t, map[string]tailnetAnswer{
				routes:                      c.read,
				"POST /device/nEDGE/routes": {body: `{"advertisedRoutes":["10.0.0.0/24","10.0.1.0/24"],"enabledRoutes":["10.0.0.0/24","10.0.1.0/24"]}`},
			})
			r := tailnetRegistry(t, api)
			r.Env.Held = lentTailnet(t)
			res, err := r.runAction(t.Context(), runtime.ResourceKindTailscaleDevice, "approve-routes", Object{"name": "an-edge"}, nil, c.apply)
			if c.read.status != 0 || c.name == "malformed routes" {
				if failure, _, _ := runtime.Classify(err); err == nil || failure != c.failure {
					t.Fatalf("%v %q", err, failure)
				}
				return
			}
			if err != nil || res.Changed != c.changed {
				t.Fatalf("%v %#v", err, res)
			}
			seen, posted := api.sent("POST /device/nEDGE/routes")
			if posted != (c.posted != "") || (posted && seen.body != c.posted) {
				t.Fatalf("posted %v %q", posted, seen.body)
			}
			if posted && !reflect.DeepEqual(res.Status.(runtime.TailscaleDeviceApproveRoutesStatus).EnabledRoutes, []string{"10.0.0.0/24", "10.0.1.0/24"}) {
				t.Fatalf("%#v", res.Status)
			}
		})
	}
}

const (
	livePolicy     = `{"acls":[{"action":"accept","src":["*"],"dst":["*:*"]}],"tests":[{"src":"a-laptop","accept":["a-server:443"]}]}`
	declaredPolicy = `{"acls":[{"action":"accept","src":["a-laptop"],"dst":["a-server:443"]}],"tests":[{"src":"a-laptop","accept":["a-server:443"]}]}`
)

func policyReconcile(t *testing.T, api *tailnetAPIServer, document string, apply bool) (Result, error) {
	t.Helper()
	r := tailnetRegistry(t, api)
	return r.runAction(t.Context(), runtime.ResourceKindTailscalePolicy, "reconcile", Object{"document": document}, nil, apply)
}

// The write is held to the version of the read it was compared with, never a
// second GET, and is the only check an apply asks of Tailscale: the write runs
// the document's tests.
func TestPolicyWriteUsesTheETagOfTheComparedRead(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{
		"GET /tailnet/-/acl": {body: livePolicy, etag: `"v1"`},
		"POST /tailnet/-/acl": {body: declaredPolicy, then: map[string]tailnetAnswer{
			"GET /tailnet/-/acl": {body: declaredPolicy, etag: `"v2"`},
		}},
	})
	res, err := policyReconcile(t, api, declaredPolicy, true)
	if err != nil || !res.Changed {
		t.Fatalf("%v %#v", err, res)
	}
	want := []string{"POST /oauth/token", "GET /tailnet/-/acl", "POST /tailnet/-/acl", "GET /tailnet/-/acl"}
	if got := api.requests(); !reflect.DeepEqual(got, want) {
		t.Fatalf("%v", got)
	}
	if write, _ := api.sent("POST /tailnet/-/acl"); write.ifMatch != `"v1"` {
		t.Fatalf("If-Match %q", write.ifMatch)
	}
}

// An approved document is applied whatever it opens or whichever tests it
// drops: the person who approved it judged that, and Tailscale runs the tests
// it keeps on the write.
func TestApprovedPolicyDroppingADenyTestApplies(t *testing.T) {
	live := `{"grants":[],"tests":[{"src":"a-laptop","accept":["a-server:443"],"deny":["a-server:22"]}]}`
	declared := `{"grants":[{"src":["a-laptop"],"dst":["a-server"],"ip":["22"]}],"tests":[{"src":"a-laptop","accept":["a-server:443"]}]}`
	untested := `{"grants":[{"src":["a-laptop"],"dst":["a-server"],"ip":["22"]}]}`
	for _, document := range []string{declared, untested} {
		api := newTailnetAPI(t, map[string]tailnetAnswer{
			"GET /tailnet/-/acl": {body: live, etag: `"v1"`},
			"POST /tailnet/-/acl": {body: document, then: map[string]tailnetAnswer{
				"GET /tailnet/-/acl": {body: document, etag: `"v2"`},
			}},
		})
		res, err := policyReconcile(t, api, document, true)
		if err != nil || !res.Changed {
			t.Fatalf("%s: %v %#v", document, err, res)
		}
		if write, wrote := api.sent("POST /tailnet/-/acl"); !wrote || write.body != document {
			t.Fatalf("%s: wrote %v %q", document, wrote, write.body)
		}
	}
}

// A write Tailscale refuses for a failing test says what Tailscale said.
func TestPolicyWriteRefusedByItsTestsSaysWhy(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{
		"GET /tailnet/-/acl":  {body: livePolicy, etag: `"v1"`},
		"POST /tailnet/-/acl": {status: http.StatusBadRequest, body: `{"message":"test(s) failed","data":[{"user":"a-laptop","errors":["a-server:443 denied"]}]}`},
	})
	_, err := policyReconcile(t, api, declaredPolicy, true)
	if err == nil || !strings.Contains(err.Error(), "test(s) failed; a-laptop: a-server:443 denied") {
		t.Fatalf("%v", err)
	}
}

func TestPolicyWriteRefusedWithoutETag(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{
		"GET /tailnet/-/acl":           {body: livePolicy},
		"POST /tailnet/-/acl/validate": {},
	})
	_, err := policyReconcile(t, api, declaredPolicy, true)
	if !errors.Is(err, errNoPolicyVersion) {
		t.Fatalf("%v", err)
	}
	if _, wrote := api.sent("POST /tailnet/-/acl"); wrote {
		t.Fatal("nothing is written without a version")
	}
}

func TestPolicyWriteRefusedWhenThePolicyChangedMeanwhile(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{
		"GET /tailnet/-/acl":           {body: livePolicy, etag: `"v1"`},
		"POST /tailnet/-/acl/validate": {},
		"POST /tailnet/-/acl":          {status: http.StatusPreconditionFailed},
	})
	if _, err := policyReconcile(t, api, declaredPolicy, true); !errors.Is(err, errPolicyChanged) {
		t.Fatalf("%v", err)
	}
}

// A policy that is valid JSON but not an object is refused, declared or live.
func TestNonObjectPolicyIsRefused(t *testing.T) {
	for _, declared := range []string{`[]`, `"policy"`, `null`, `42`} {
		api := newTailnetAPI(t, nil)
		if _, err := policyReconcile(t, api, declared, true); !errors.Is(err, errPolicyNotObject) {
			t.Errorf("declared %s: %v", declared, err)
		}
		if got := api.requests(); len(got) != 0 {
			t.Errorf("declared %s asked Tailscale %v", declared, got)
		}
	}
	for _, live := range []string{`[{"src":"a"}]`, `"policy"`} {
		api := newTailnetAPI(t, map[string]tailnetAnswer{"GET /tailnet/-/acl": {body: live, etag: `"v1"`}})
		if _, err := policyReconcile(t, api, declaredPolicy, true); !errors.Is(err, errPolicyNotObject) {
			t.Errorf("live %s: %v", live, err)
		}
		if _, wrote := api.sent("POST /tailnet/-/acl"); wrote {
			t.Errorf("live %s was overwritten", live)
		}
	}
	if _, err := policyReconcile(t, newTailnetAPI(t, nil), `{"tests": [`, true); err == nil || errors.Is(err, errPolicyNotObject) {
		t.Errorf("unreadable JSON is its own refusal: %v", err)
	}
}

func TestPolicyReconcileDecisions(t *testing.T) {
	reordered := `{"tests":[{"accept":["a-server:443"],"src":"a-laptop"}],"acls":[{"dst":["a-server:443"],"src":["a-laptop"],"action":"accept"}]}`
	cases := []struct {
		name      string
		live      string
		validate  tailnetAnswer
		declared  string
		changed   bool
		refusal   string
		validated bool
	}{
		{name: "current whatever the key order", live: reordered, declared: declaredPolicy},
		{name: "current but untested", live: `{"acls":[]}`, declared: `{"acls":[]}`},
		{name: "passes its tests", live: livePolicy, declared: declaredPolicy, changed: true, validated: true},
		{name: "fails its tests", live: livePolicy, declared: declaredPolicy, validated: true,
			validate: tailnetAnswer{body: `{"message":"test(s) failed","data":[{"user":"a-laptop","errors":["a-server:443 denied"]}]}`},
			refusal:  "does not pass its own tests; not applied: test(s) failed; a-laptop: a-server:443 denied"},
		{name: "empty verdict passes", live: livePolicy, declared: declaredPolicy, changed: true, validated: true, validate: tailnetAnswer{body: `{}`}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			api := newTailnetAPI(t, map[string]tailnetAnswer{
				"GET /tailnet/-/acl":           {body: c.live, etag: `"v1"`},
				"POST /tailnet/-/acl/validate": c.validate,
			})
			res, err := policyReconcile(t, api, c.declared, false)
			if c.refusal != "" {
				if err == nil || !strings.Contains(err.Error(), c.refusal) {
					t.Fatalf("%v", err)
				}
			} else if err != nil || res.Changed != c.changed {
				t.Fatalf("%v %#v", err, res)
			}
			if _, validated := api.sent("POST /tailnet/-/acl/validate"); validated != c.validated {
				t.Fatalf("validated %v", validated)
			}
			if _, wrote := api.sent("POST /tailnet/-/acl"); wrote {
				t.Fatal("a plan writes nothing")
			}
		})
	}
}

func TestPolicyPrettyIsSortedAndKeepsNumbers(t *testing.T) {
	got := tailnetPolicyDocument(`{"b":1,"a":{"d":12345678901234567890,"c":"<x>"}}`).pretty()
	want := "{\n  \"a\": {\n    \"c\": \"<x>\",\n    \"d\": 12345678901234567890\n  },\n  \"b\": 1\n}"
	if got != want {
		t.Fatalf("%s", got)
	}
}

// A withheld setting is null in the record and a refused part, never false.
func TestTailscaleSettingsWithheldIsNullAndRefused(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{
		"GET /tailnet/-/settings": {body: `{"devicesApprovalOn":true,"devicesKeyDurationDays":90,"aclsExternallyManagedOn":null}`},
	})
	ctx, ledger := withLedger()
	records, err := tailnetRegistry(t, api).tailscaleSettings(ctx)
	if err != nil {
		t.Fatal(err)
	}
	got := asRecords(records)[0]
	if got["devices_approval_on"] != true || got["devices_key_duration_days"] != float64(90) || got["https_enabled"] != nil || got["acls_externally_managed_on"] != nil {
		t.Fatalf("%#v", got)
	}
	parts := []string{}
	for _, entry := range ledger.entries {
		if entry.Refusal != runtime.FailureClassPermission {
			t.Errorf("%#v", entry)
		}
		parts = append(parts, string(entry.Part))
	}
	if !reflect.DeepEqual(parts, []string{"https", "acl_management"}) {
		t.Fatalf("%v", parts)
	}
}

func TestTailscaleSettingsOfTheWrongTypeAreAnError(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{"GET /tailnet/-/settings": {body: `{"devicesApprovalOn":"yes"}`}})
	if _, err := tailnetRegistry(t, api).tailscaleSettings(t.Context()); err == nil {
		t.Fatal("a setting of the wrong type is not coerced")
	}
}

func TestTailscaleDNSNamesEachResolversAddress(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{"GET /tailnet/-/dns/configuration": {body: `{
		"nameservers": [{"address": "198.51.100.53"}, {"address": "192.0.2.53"}],
		"splitDNS": {"corp.example.com": [{"address": "192.0.2.54", "useWithExitNode": true}]},
		"searchPaths": ["example.com"],
		"preferences": {"magicDNS": true, "overrideLocalDNS": true}}`}})
	records, err := tailnetRegistry(t, api).tailscaleDNS(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	want := runtime.TailscaleDNSRecord{Record: "dns", Nameservers: []string{"198.51.100.53", "192.0.2.53"}, OverrideLocalDNS: true, MagicDNS: true,
		SearchPaths: []string{"example.com"}, SplitDNS: map[string][]string{"corp.example.com": {"192.0.2.54"}}}
	if !reflect.DeepEqual(records[0], want) {
		t.Fatalf("%#v", records[0])
	}
	api.answer("GET /tailnet/-/dns/configuration", tailnetAnswer{body: `{"nameservers": [53]}`})
	if _, err := tailnetRegistry(t, api).tailscaleDNS(t.Context()); err == nil {
		t.Fatal("a resolver of another shape is an error")
	}
}

func TestTailscaleUsersFromTheOfficialModel(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{"GET /tailnet/-/users": {body: `{"users": [
		{"id": "u1", "displayName": "Test User", "loginName": "user@example.com", "role": "owner", "status": "active",
		 "created": "2026-01-01T00:00:00Z", "lastSeen": "2026-09-01T12:30:00+02:00"},
		{"displayName": "no id"}]}`}})
	records, err := tailnetRegistry(t, api).tailscaleUsers(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	want := []runtime.TailscaleUserRecord{{ID: "u1", DisplayName: "Test User", LoginName: "user@example.com", Role: "owner", Status: "active",
		Created: "2026-01-01T00:00:00Z", LastSeen: "2026-09-01T10:30:00Z"}}
	if !reflect.DeepEqual(records, want) {
		t.Fatalf("%#v", records)
	}
	api.answer("GET /tailnet/-/users", tailnetAnswer{body: `{"users": [{"id": "u1", "created": "yesterday"}]}`})
	if _, err := tailnetRegistry(t, api).tailscaleUsers(t.Context()); err == nil {
		t.Fatal("a timestamp that is not one is an error")
	}
}

// The client's own key as Tailscale's API answers it (Key): its
// scopes are what HQ judges it by, and a refused read leaves them unread.
func TestTailscaleOAuthClientIsReadFromItsOwnKey(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{"GET /tailnet/-/keys/client-id": {body: `{
		"id": "client-id", "keyType": "client", "description": "hq-observer", "created": "2026-01-01T00:00:00Z",
		"expires": "0001-01-01T00:00:00Z", "invalid": false, "scopes": ["devices:core", "dns:read"], "tags": ["tag:hq"]}`}})
	records, err := tailnetRegistry(t, api).tailscaleOAuthClient(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	want := []runtime.TailscaleOAuthClientRecord{{ConnectionRef: "example-tailnet", ID: "client-id", KeyType: new("client"), Scopes: &[]string{"devices:core", "dns:read"}, Tags: &[]string{"tag:hq"}}}
	if !reflect.DeepEqual(records, want) {
		t.Fatalf("%#v", records)
	}
	for _, answer := range []tailnetAnswer{
		{status: http.StatusForbidden, body: `{"message":"forbidden"}`},
		// The bare key, as a credential without oauth_keys:read is answered.
		{body: `{"id": "client-id", "created": "2026-01-01T00:00:00Z", "expires": "0001-01-01T00:00:00Z", "invalid": false}`},
		// Its type, with its scopes and tags withheld.
		{body: `{"id": "client-id", "keyType": "client", "created": "2026-01-01T00:00:00Z", "expires": "0001-01-01T00:00:00Z", "invalid": false}`},
	} {
		api.answer("GET /tailnet/-/keys/client-id", answer)
		records, err = tailnetRegistry(t, api).tailscaleOAuthClient(t.Context())
		if err != nil {
			t.Fatal(err)
		}
		// As the bridge carries it to HQ.
		if sent, _ := runtime.EncodePayload(records[0]); string(sent) != `{"connection_ref":"example-tailnet","id":"client-id","scopes":null}` {
			t.Fatalf("a key read without its grants is unread, never granted nothing: %s", sent)
		}
	}
	api.answer("GET /tailnet/-/keys/client-id", tailnetAnswer{status: http.StatusUnauthorized, body: `{"message":"unauthorized"}`})
	if _, err := tailnetRegistry(t, api).tailscaleProbe(t.Context(), ""); err == nil {
		t.Fatal("a probe the API refuses fails")
	}
}

const apiDevices = `{"devices": [
	{"hostname": "an-edge", "name": "an-edge.example.ts.net", "id": "1001", "nodeId": "nEDGE", "nodeKey": "node-key-1", "connectedToControl": true,
	 "expires": "2027-01-01T00:00:00Z", "keyExpiryDisabled": false, "addresses": ["192.0.2.2"], "os": "linux",
	 "authorized": true, "user": "ops@example.com", "tags": ["tag:server", "tag:edge"],
	 "advertisedRoutes": ["0.0.0.0/0", "::/0"], "enabledRoutes": ["0.0.0.0/0"],
	 "clientConnectivity": {"endpoints": ["192.0.2.10:41641"]}, "sshEnabled": true,
	 "tailnetLockKey": "nlpub:0f4e1c9a2b7d3e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7"},
	{"hostname": "a-laptop", "name": "a-laptop.example.ts.net.", "lastSeen": "2026-09-01T00:00:00Z",
	 "expires": "2027-01-01T00:00:00Z", "keyExpiryDisabled": true, "authorized": false},
	{"hostname": "a-phone", "nodeId": "nTWIN", "addresses": ["192.0.2.9"], "user": "twin@example.com", "authorized": false}]}`

func TestDeviceInventoryFromTheAPI(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{"GET /tailnet/-/devices?fields=all": {body: apiDevices}})
	records, err := tailnetRegistry(t, api).tailscaleDeviceInventory(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	edge, laptop := records[0], records[1]
	if edge.NodeID != "nEDGE" {
		t.Fatalf("a device is keyed by the API's stable nodeId, never its legacy id: %q", edge.NodeID)
	}
	raw, _ := json.Marshal(edge)
	var carried struct {
		LockKey string `json:"lock_key"`
	}
	if json.Unmarshal(raw, &carried) != nil || carried.LockKey != "tlpub:0f4e1c9a2b7d3e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7" {
		t.Fatalf("each device carries its tailnet lock key, which the signers are matched by: %s", raw)
	}
	if edge.Name != "an-edge" || !edge.Online || edge.KeyExpires != "2027-01-01T00:00:00Z" || !*edge.Authorized ||
		!reflect.DeepEqual(*edge.Tags, []string{"tag:edge", "tag:server"}) ||
		!reflect.DeepEqual(*edge.AdvertisedRoutes, []string{"0.0.0.0/0", "::/0"}) || !reflect.DeepEqual(*edge.EnabledRoutes, []string{"0.0.0.0/0"}) ||
		!reflect.DeepEqual(edge.Endpoints, []string{"192.0.2.10:41641"}) || *edge.KeyExpiryDisabled {
		t.Fatalf("%#v", edge)
	}
	if laptop.DNSName != "a-laptop.example.ts.net" || laptop.KeyExpires != "" || laptop.LastSeen != "2026-09-01T00:00:00Z" || *laptop.Authorized ||
		!reflect.DeepEqual(laptop.Endpoints, []string{}) || !*laptop.KeyExpiryDisabled {
		t.Fatalf("%#v", laptop)
	}
	api.answer("GET /tailnet/-/devices?fields=all", tailnetAnswer{body: `{"devices": [{"hostname": "x", "authorized": "yes"}]}`})
	if _, err := tailnetRegistry(t, api).tailscaleDeviceInventory(t.Context()); err == nil {
		t.Fatal("a device of the wrong shape is an error, not skipped")
	}
}

func TestDeviceInventoryCarriesWhetherTheClientUpdatesItself(t *testing.T) {
	carried := func(answer tailnetAnswer) string {
		t.Helper()
		api := newTailnetAPI(t, map[string]tailnetAnswer{
			"GET /tailnet/-/devices?fields=all": {body: apiDevices},
			"GET /device/nEDGE/attributes":      answer,
		})
		records, err := tailnetRegistry(t, api).tailscaleDeviceInventory(t.Context())
		if err != nil {
			t.Fatal(err)
		}
		// As the bridge carries it to HQ.
		sent, _ := runtime.EncodePayload(records[0])
		var record struct {
			AutoUpdate json.RawMessage `json:"auto_update"`
		}
		if err := json.Unmarshal(sent, &record); err != nil {
			t.Fatal(err)
		}
		return string(record.AutoUpdate)
	}
	for _, want := range []string{"true", "false"} {
		if got := carried(tailnetAnswer{body: `{"attributes": {"node:os": "linux", "node:tsAutoUpdate": ` + want + `}}`}); got != want {
			t.Fatalf("auto-update %s is carried as %s", want, got)
		}
	}
	for _, unread := range []tailnetAnswer{
		{status: http.StatusForbidden, body: `{"message":"forbidden"}`},
		{body: `{"attributes": {"node:os": "linux"}}`},
	} {
		if got := carried(unread); got != "" {
			t.Fatalf("an auto-update setting the API did not say is unread, never off: %s", got)
		}
	}
}

func TestDeviceInventoryFromTheLocalReading(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{
		"GET /tailnet/-/devices?fields=all": {body: apiDevices},
		"GET /tailnet/-/acl":                {body: `{"grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]}]}`},
		"POST /tailnet/-/acl/preview?type=ipport&previewFor=192.0.2.9%3A22": {body: `{"matches": [{"users": ["twin@example.com"], "ports": ["*:22"], "lineNumber": 1}]}`},
	})
	r := tailnetRegistry(t, api)
	r.Env.Held = lentTailnet(t)
	records, err := r.tailscaleDeviceInventory(t.Context())
	if err != nil || len(records) != 5 {
		t.Fatalf("%v %#v", err, records)
	}
	self, edge, server, phone, twin := records[0], records[1], records[2], records[3], records[4]
	if self.NodeID != "nSELF" || edge.NodeID != "nEDGE" || server.NodeID != "nSERV" {
		t.Fatalf("each device carries the daemon's stable id: %q %q %q", self.NodeID, edge.NodeID, server.NodeID)
	}
	if !self.Self || edge.Self || *edge.User != "ops@example.com" || !reflect.DeepEqual(*edge.EnabledRoutes, []string{"0.0.0.0/0"}) ||
		server.Authorized != nil {
		t.Fatalf("%#v\n%#v\n%#v", self, edge, server)
	}
	if phone.Authorized != nil || *phone.User != "owner@example.com" || *twin.Authorized || *twin.User != "twin@example.com" || len(*phone.Reach) != 0 || len(*twin.Reach) != 1 {
		t.Fatalf("two devices of one hostname each keep their own facts: %#v\n%#v", phone, twin)
	}
}

// What only the API says is a refused part, and no member of a record, when
// it does not answer: refused, or never asked for want of a credential. The
// daemon's own word on a device's tags and owner stands.
func TestADeviceTheAPIDidNotDescribeSaysOnlyWhatTheDaemonDoes(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{"GET /tailnet/-/devices?fields=all": {status: http.StatusForbidden}})
	keyless := New(runtime.Environment{}, supplied(), &fakeHTTP{})
	for name, r := range map[string]*Registry{"refused": tailnetRegistry(t, api), "no credential": keyless} {
		t.Run(name, func(t *testing.T) {
			r.Env.Held = lentTailnet(t)
			ctx, ledger := withLedger()
			records, err := r.tailscaleDeviceInventory(ctx)
			if err != nil || len(ledger.entries) != 1 || ledger.entries[0].Part != "settings" {
				t.Fatalf("%v %+v", err, ledger.entries)
			}
			sent, _ := runtime.EncodePayload(records)
			var devices []map[string]any
			if err := json.Unmarshal(sent, &devices); err != nil {
				t.Fatal(err)
			}
			for i, said := range []map[string]any{
				{"online": true},
				{"online": true, "tags": []any{"tag:server"}, "user": ""},
				{"online": true, "advertised_routes": []any{"0.0.0.0/0", "::/0"}, "enabled_routes": []any{"0.0.0.0/0", "::/0"}},
				{"online": false, "tags": []any{}, "user": "owner@example.com"},
			} {
				for _, member := range []string{
					"online", "user", "tags", "advertised_routes", "enabled_routes", "authorized", "lock_error", "lock_key", "update_available",
					"client_version", "auto_update", "ssh_enabled", "blocks_incoming", "external", "key_expiry_disabled", "reach",
				} {
					if got := devices[i][member]; !reflect.DeepEqual(got, said[member]) {
						t.Errorf("%s of %v is %v, want %v", member, devices[i]["name"], got, said[member])
					}
				}
			}
		})
	}
}

func TestTailnetPolicyInventoryKeepsWhatWasReadBeforeARefusal(t *testing.T) {
	api := newTailnetAPI(t, map[string]tailnetAnswer{
		"GET /tailnet/-/acl": {body: `{
			"nodeAttrs": [{"app": {"tailscale.com/app-connectors": [{"name": "example-connector", "connectors": ["tag:server"], "domains": ["example.test"]}]}}],
			"groups": {"group:eng": ["user2", "user1"]},
			"tagOwners": {"tag:server": ["group:eng"]},
			"grants": [{"src": ["group:eng"], "dst": ["tag:server"], "ip": ["*"]}],
			"tests": [{"src": "user1", "accept": ["tag:server:443"]}]}`},
		"GET /tailnet/-/settings":        {body: `{"httpsEnabled": true}`},
		"GET /tailnet/-/dns/preferences": {body: `{"magicDNS": true}`},
		"GET /tailnet/-/dns/nameservers": {status: 403},
		"GET /tailnet/-/services":        {body: `{"vipServices": [{"name": "svc:example", "addrs": ["192.0.2.9"], "ports": ["tcp:443"], "comment": "Example service"}]}`},
	})
	ctx, ledger := withLedger()
	records, err := tailnetRegistry(t, api).tailnetPolicyInventory(ctx)
	if err != nil {
		t.Fatal(err)
	}
	record := records[0]
	if record.Settings == nil || record.DNS == nil || record.DNS.MagicDNS == nil || !*record.DNS.MagicDNS {
		t.Fatalf("%+v %+v", record.Settings, record.DNS)
	}
	if len(record.AppConnectors) != 1 || len(record.Services) != 1 || !reflect.DeepEqual(record.Groups, []runtime.PolicyGroup{{Name: "group:eng", Members: []string{"user1", "user2"}}}) {
		t.Fatalf("%#v", record)
	}
	if len(record.Tests) != 1 {
		t.Fatalf("%+v", record.Tests)
	}
	if len(ledger.entries) != 1 || ledger.entries[0].Part != "dns" || ledger.entries[0].Refusal != runtime.FailureClassPermission {
		t.Fatalf("%#v", ledger.entries)
	}
}

// The reading names every node attribute target holding funnel, without
// which no node can publish to the internet; none is an empty list, not an
// absent one.
func TestTailnetPolicyNamesEachNodeHoldingFunnel(t *testing.T) {
	for name, tc := range map[string]struct {
		attrs string
		want  []string
	}{
		"granted": {`[{"target": ["tag:web", "autogroup:member"], "attr": ["funnel", "mullvad"]}, {"target": ["tag:db"], "attr": ["mullvad"]}]`, []string{"autogroup:member", "tag:web"}},
		"none":    {`[{"target": ["tag:db"], "attr": ["mullvad"]}]`, []string{}},
		"absent":  {`[]`, []string{}},
	} {
		t.Run(name, func(t *testing.T) {
			api := newTailnetAPI(t, map[string]tailnetAnswer{
				"GET /tailnet/-/acl": {body: `{"nodeAttrs": ` + tc.attrs + `, "grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]}]}`},
			})
			ctx, _ := withLedger()
			records, err := tailnetRegistry(t, api).tailnetPolicyInventory(ctx)
			if err != nil {
				t.Fatal(err)
			}
			record := records[0]
			raw, _ := json.Marshal(record)
			var said struct {
				Funnel []string `json:"funnel"`
			}
			if json.Unmarshal(raw, &said) != nil || said.Funnel == nil || !reflect.DeepEqual(said.Funnel, tc.want) {
				t.Fatalf("funnel %s, want %v", raw, tc.want)
			}
		})
	}
}

// The ports asked about include the one each SSH connection declares, so a
// host that moved SSH off 22 is still answered for. A connection whose port
// does not parse adds nothing.
func TestReachAsksAboutDeclaredSSHPorts(t *testing.T) {
	r := New(runtime.Environment{}, supplied(
		sshConnection("edge", connections.SSHTransport{Host: "192.0.2.9", User: "hq", Port: "2222", HostKey: "ssh-ed25519 AAAA"}),
		sshConnection("odd", connections.SSHTransport{Host: "192.0.2.10", User: "hq", Port: "ssh", HostKey: "ssh-ed25519 AAAA"}),
	), &fakeHTTP{})
	if got := r.portsWorthAsking(t.Context()); !slices.Equal(got, []int{22, 53, 80, 443, 2222}) {
		t.Fatalf("tailnet reach ports = %v", got)
	}
}
