package providers

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// workerRoutes answer as Cloudflare's API reference shows List Workers, List
// Domains, List Deployments, Get Worker Version, Get Worker subdomain, the
// account's subdomain and Get Script Settings: two Workers, the first
// deployed twice, serving one version tagged by its deploy and binding HQ's
// answers dataset among its other bindings, and answering on workers.dev; the
// second never deployed, on a custom domain and at Preview URLs.
func workerRoutes(graphql, sql http.HandlerFunc) map[string]http.HandlerFunc {
	return map[string]http.HandlerFunc{
		"GET /accounts": answer([]any{map[string]any{"id": "acct"}}),
		"GET /accounts/acct/workers/scripts": answer([]any{
			map[string]any{"id": "example-events", "created_on": "2026-01-01T00:00:00Z", "handlers": []string{"fetch"}},
			map[string]any{"id": "example-quiet"},
		}),
		"GET /accounts/acct/workers/domains": answer([]any{map[string]any{
			"id": "dom-1", "hostname": "site.example.com", "service": "example-quiet", "zone_id": "zone", "zone_name": "example.com", "cert_id": "cert", "environment": "production",
		}}),
		"GET /accounts/acct/workers/scripts/example-events/deployments": answer(map[string]any{"deployments": []any{
			map[string]any{
				"id": "dep-new", "created_on": "2026-01-09T18:30:00.000000Z", "source": "wrangler", "strategy": "percentage", "author_email": "someone@example.com",
				"versions":    []any{map[string]any{"version_id": "ver-7", "percentage": 100}},
				"annotations": map[string]any{"workers/triggered_by": "deployment"},
			},
			map[string]any{"id": "dep-old", "created_on": "2026-01-02T00:00:00Z", "source": "dash", "strategy": "percentage", "versions": []any{map[string]any{"version_id": "ver-6", "percentage": 100}}},
		}}),
		"GET /accounts/acct/workers/workers/example-events/versions/ver-7": answer(map[string]any{
			"id": "ver-7", "number": 7, "created_on": "2026-01-09T18:29:00Z", "urls": []any{},
			"annotations": map[string]any{"workers/tag": "0123456789abcdef0123456789abcdef", "workers/triggered_by": "upload"},
			"bindings": []any{
				map[string]any{"type": "durable_object_namespace", "name": "HUB", "class_name": "Hub"},
				map[string]any{"type": "plain_text", "name": "GREETING", "text": "a value never kept"},
				map[string]any{"type": "analytics_engine", "name": "ANSWERS", "dataset": "hq_events"},
			},
		}),
		"GET /accounts/acct/workers/workers/example-events/versions/ver-6": answer(map[string]any{
			"id": "ver-6", "number": 6, "bindings": []any{map[string]any{"type": "d1", "name": "OLD", "id": "db"}},
		}),
		"GET /accounts/acct/workers/scripts/example-events/subdomain": answer(map[string]any{"enabled": true, "previews_enabled": false}),
		"GET /accounts/acct/workers/subdomain":                        answer(map[string]any{"subdomain": "example-account"}),
		"GET /accounts/acct/workers/scripts/example-events/script-settings": answer(map[string]any{
			"logpush": false, "tags": []any{}, "tail_consumers": []any{},
			"observability": map[string]any{"enabled": true, "logs": map[string]any{"enabled": false, "invocation_logs": true}, "traces": map[string]any{"enabled": true}},
		}),
		"GET /accounts/acct/workers/scripts/example-quiet/deployments":     answer(map[string]any{"deployments": []any{}}),
		"GET /accounts/acct/workers/scripts/example-quiet/subdomain":       answer(map[string]any{"enabled": false, "previews_enabled": true}),
		"GET /accounts/acct/workers/scripts/example-quiet/script-settings": answer(map[string]any{"observability": map[string]any{"enabled": true}}),
		"POST /graphql": graphql,
		"POST /accounts/acct/analytics_engine/sql": sql,
	}
}

// uninvoked answers the Workers analytics query with no Worker invoked.
func uninvoked(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"data": map[string]any{"viewer": map[string]any{"accounts": []any{map[string]any{"workersInvocationsAdaptive": []any{}}}}}})
}

// answers answers an Analytics Engine query as its FORMAT JSON shape in
// Cloudflare's spec (analytics-engine_JsonFormatResponse), keeping the query.
func answers(asked *string, rows ...map[string]any) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		query, _ := io.ReadAll(r.Body)
		*asked = string(query)
		writeJSON(w, http.StatusOK, map[string]any{
			"meta": []any{
				map[string]any{"name": "route", "type": "String"}, map[string]any{"name": "status", "type": "Float64"},
				map[string]any{"name": "requests", "type": "UInt64"}, map[string]any{"name": "last_hour", "type": "UInt64"},
			},
			"data": rows, "rows": len(rows),
		})
	}
}

// A Worker's deployments are its latest, newest first, each version with its
// number and tag; its bindings are the serving versions' by type and name
// alone; it answers at its custom domains and, where enabled, its
// workers.dev address and Preview URLs, under the account's subdomain read
// once a sweep; logs follow observability unless a logs block says
// otherwise; and its invocations this month are its row of one query over
// the account, a Worker with no row not invoked.
func TestWorkersReadDeploymentsAddressesSettingsAndUsage(t *testing.T) {
	var window map[string]string
	graphql := func(w http.ResponseWriter, r *http.Request) {
		var request struct {
			Variables map[string]string `json:"variables"`
		}
		_ = json.NewDecoder(r.Body).Decode(&request)
		window = request.Variables
		writeJSON(w, http.StatusOK, map[string]any{"data": map[string]any{"viewer": map[string]any{"accounts": []any{map[string]any{
			"workersInvocationsAdaptive": []any{map[string]any{
				"sum": map[string]any{"requests": 120, "errors": 3, "subrequests": 0, "cpuTimeUs": 91_000}, "quantiles": map[string]any{"cpuTimeP50": 206, "cpuTimeP99": 1800.5},
				"dimensions": map[string]any{"scriptName": "example-events"},
			}},
		}}}}})
	}
	var query string
	r, fake := newCloudflare(t, workerRoutes(graphql, answers(&query)))
	sweep, done := r.BeginSnapshot(t.Context())
	defer done()
	records, err := r.cloudflareWorkers(sweep)
	if err != nil || len(records) != 2 {
		t.Fatalf("%v %+v", err, records)
	}
	if window["account"] != "acct" || window["since"] != "2026-01-01T00:00:00Z" || window["until"] != "2026-01-10T12:00:00Z" {
		t.Errorf("window %v", window)
	}
	events := records[0].(runtime.CloudflareWorkerRecord)
	want := []runtime.CloudflareWorkerWorkerDeploymentRecord{
		{ID: "dep-new", CreatedOn: "2026-01-09T18:30:00.000000Z", Source: "wrangler", AuthorEmail: "someone@example.com", Versions: []runtime.CloudflareWorkerWorkerVersionRecord{{ID: "ver-7", Number: 7, Percentage: 100, Tag: "0123456789abcdef0123456789abcdef"}}},
		{ID: "dep-old", CreatedOn: "2026-01-02T00:00:00Z", Source: "dash", Versions: []runtime.CloudflareWorkerWorkerVersionRecord{{ID: "ver-6", Number: 6, Percentage: 100}}},
	}
	if events.Name != "example-events" || !reflect.DeepEqual(events.Deployments, want) {
		t.Errorf("deployments %+v", events.Deployments)
	}
	bindings := []runtime.CloudflareWorkerWorkerBindingRecord{{Type: "durable_object_namespace", Name: "HUB"}, {Type: "plain_text", Name: "GREETING"}, {Type: "analytics_engine", Name: "ANSWERS"}}
	if !slices.Equal(events.Bindings, bindings) {
		t.Errorf("bindings %+v", events.Bindings)
	}
	if events.Subdomain != "example-account" || !events.OnWorkersDev || events.Previews || len(events.Domains) != 0 || events.Logs || !events.Traces {
		t.Errorf("addresses and settings %+v", events)
	}
	if *events.Requests != 120 || *events.Errors != 3 || *events.CPUTimeUs != 91_000 || *events.CPUTimeP50Us != 206 || *events.CPUTimeP99Us != 1800.5 {
		t.Errorf("invocations %+v", events)
	}
	quiet := records[1].(runtime.CloudflareWorkerRecord)
	if len(quiet.Deployments) != 0 || *quiet.Requests != 0 || *quiet.Errors != 0 || *quiet.CPUTimeUs != 0 || quiet.CPUTimeP50Us != nil {
		t.Errorf("%+v", quiet)
	}
	if !slices.Equal(quiet.Domains, []string{"site.example.com"}) || quiet.Subdomain != "example-account" || quiet.OnWorkersDev || !quiet.Previews || !quiet.Logs || quiet.Traces {
		t.Errorf("addresses and settings %+v", quiet)
	}
	if asked := fake.count("GET", "/accounts/acct/workers/subdomain"); asked != 1 {
		t.Errorf("the account's subdomain, both Workers' in one sweep, was read %d times", asked)
	}
}

// A Worker whose serving version binds HQ's answers dataset carries its count
// of each route and status over the day and its last hour, weighed for
// sampling; one binding none was never counted, so it claims no answers. A
// UInt64 count arrives quoted, as production answers it, or bare, as the
// spec's example shows it.
func TestWorkersAnswersAreCountedForAVersionBindingTheDataset(t *testing.T) {
	var query string
	r, _ := newCloudflare(t, workerRoutes(uninvoked, answers(&query,
		map[string]any{"route": "/github", "status": 202, "requests": "118", "last_hour": "0"},
		map[string]any{"route": "/github", "status": 401, "requests": 9, "last_hour": 9},
	)))
	records, err := r.cloudflareWorkers(t.Context())
	if err != nil || len(records) != 2 {
		t.Fatalf("%v %+v", err, records)
	}
	events, quiet := records[0].(runtime.CloudflareWorkerRecord), records[1].(runtime.CloudflareWorkerRecord)
	want := []runtime.CloudflareWorkerWorkerAnswersRecord{
		{Route: "/github", Status: 202, Requests: 118},
		{Route: "/github", Status: 401, Requests: 9, LastHour: 9},
	}
	if events.Answers == nil || !slices.Equal(*events.Answers, want) || quiet.Answers != nil {
		t.Errorf("%+v %+v", events.Answers, quiet.Answers)
	}
	// The dataset, then the hour, the day and the minute read, as Unix seconds.
	for _, named := range []string{"FROM hq_events", "_sample_interval", "toDateTime(1768042800)", "toDateTime(1767960000)", "toDateTime(1768046400)"} {
		if !strings.Contains(query, named) {
			t.Errorf("%q lacks %q", query, named)
		}
	}
}

// Analytics refused is the invocations part refused: the Workers still read,
// and none of them claims a count.
func TestWorkersInvocationsRefusedIsARefusedPart(t *testing.T) {
	r, _ := newCloudflare(t, workerRoutes(func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{"data": nil, "errors": []any{map[string]any{"message": "Authentication error"}}})
	}, answers(new(string))))
	ledger := &refusals{}
	records, err := r.cloudflareWorkers(context.WithValue(t.Context(), refusalKey{}, ledger))
	if err != nil || len(records) != 2 {
		t.Fatalf("%v %+v", err, records)
	}
	if events := records[0].(runtime.CloudflareWorkerRecord); events.Requests != nil || events.Errors != nil || events.Deployments[0].Versions[0].Tag == "" {
		t.Errorf("%+v", events)
	}
	if len(ledger.entries) != 1 || ledger.entries[0].Part != runtime.PartInvocations || ledger.entries[0].Refusal != runtime.FailureClassPermission {
		t.Fatalf("%+v", ledger.entries)
	}
}

// The SQL API refuses in plain text, 403 for any credential it will not take
// (analytics-engine_Forbidden): the answers part refused, its reason in its
// words, while the rest of the Worker still reads.
func TestWorkersAnswersRefusedIsARefusedPart(t *testing.T) {
	r, _ := newCloudflare(t, workerRoutes(uninvoked, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		w.WriteHeader(http.StatusForbidden)
		_, _ = io.WriteString(w, "Authorization error")
	}))
	ledger := &refusals{}
	records, err := r.cloudflareWorkers(context.WithValue(t.Context(), refusalKey{}, ledger))
	if err != nil || len(records) != 2 {
		t.Fatalf("%v %+v", err, records)
	}
	if events := records[0].(runtime.CloudflareWorkerRecord); events.Answers != nil || events.Requests == nil || len(events.Deployments) != 2 {
		t.Errorf("%+v", events)
	}
	if len(ledger.entries) != 1 || ledger.entries[0].Part != runtime.PartAnswers || ledger.entries[0].Refusal != runtime.FailureClassPermission || !strings.Contains(ledger.entries[0].Reason, "Authorization error") {
		t.Fatalf("%+v", ledger.entries)
	}
}

// A Worker whose reading is refused is a refused part on that Worker, and the
// account's other Workers still read.
func TestAWorkerRefusedIsARefusedPartOnIt(t *testing.T) {
	routes := workerRoutes(uninvoked, answers(new(string)))
	routes["GET /accounts/acct/workers/scripts/example-quiet/script-settings"] = refusing(http.StatusInternalServerError, 10013, "An unknown error has occurred")
	r, _ := newCloudflare(t, routes)
	ledger := &refusals{}
	records, err := r.cloudflareWorkers(context.WithValue(t.Context(), refusalKey{}, ledger))
	if err != nil || len(records) != 1 || records[0].(runtime.CloudflareWorkerRecord).Name != "example-events" {
		t.Fatalf("%v %+v", err, records)
	}
	if len(ledger.entries) != 1 || ledger.entries[0].Part != runtime.PartWhole || ledger.entries[0].Scope != "example-quiet" {
		t.Fatalf("%+v", ledger.entries)
	}
}

// An account whose every Worker refuses its reading is refused parts on
// that account alone: the Workers another connection read still stand.
func TestAnAccountRefusingEveryWorkerKeepsAnothersWorkers(t *testing.T) {
	routes := workerRoutes(uninvoked, answers(new(string)))
	for _, name := range []string{"example-events", "example-quiet"} {
		key := "GET /accounts/acct/workers/scripts/" + name + "/script-settings"
		settings := routes[key]
		routes[key] = func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Authorization") == "Bearer example-refused-token" {
				refusing(http.StatusForbidden, 10000, "Authentication error")(w, r)
				return
			}
			settings(w, r)
		}
	}
	server := httptest.NewServer(&cloudflareFake{routes: routes})
	t.Cleanup(server.Close)
	client, err := runtime.NewHTTPClient("")
	if err != nil {
		t.Fatal(err)
	}
	r := New(runtime.Environment{}, supplied(
		apiTokenConnection(runtime.ConnectionProviderCloudflareAPI, "example-read", server.URL, "synthetic"),
		apiTokenConnection(runtime.ConnectionProviderCloudflareAPI, "example-refused", server.URL, "example-refused-token"),
	), client)
	records, err := r.cloudflareWorkers(context.WithValue(t.Context(), refusalKey{}, &refusals{}))
	if err != nil || len(records) != 2 || records[0].(runtime.CloudflareWorkerRecord).ConnectionRef != "example-read" {
		t.Fatalf("%v %+v", err, records)
	}
}
