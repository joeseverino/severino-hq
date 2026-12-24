package providers

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// cloudflareRefusing is Cloudflare's answer refusing with a status and one error.
func cloudflareRefusing(status, code int, message string) json.RawMessage {
	return json.RawMessage(fmt.Sprintf(`{"$status":%d,"$body":{"success":false,"errors":[{"code":%d,"message":%q}],"result":null}}`, status, code, message))
}

// A refused credential is recorded once per sweep; every later call that
// sweep is refused without reaching Cloudflare, so repeated failures cannot
// lock the token out. The next sweep asks again.
func TestRefusedCredentialIsNotRetriedThisSweep(t *testing.T) {
	e := newEstate(t, replies{"GET cloudflare.example.com/accounts": cloudflareRefusing(http.StatusForbidden, 9109, "Cannot use the access token from location: 192.0.2.1")})
	c := e.controller()
	for asked := range 2 {
		sweep, done := c.BeginSnapshot(t.Context())
		for _, kind := range []string{"cloudflare.d1_database", "cloudflare.tunnel"} {
			_, err := c.readers[kind](sweep)
			if failure, _ := runtime.Classify(err); failure != runtime.FailureClassCredential || !strings.Contains(err.Error(), "from location") {
				t.Fatalf("%v: %q", err, failure)
			}
		}
		done()
		if got := e.requests(); len(got) != asked+1 {
			t.Fatalf("the refused credential was used again: %v", got)
		}
	}
}

// A refusal's class comes from Cloudflare's code words and status; under 401
// a credential that still verifies is missing a permission, not dead.
func TestCloudflareRefusalClassification(t *testing.T) {
	verifies := json.RawMessage(`{"success":true,"result":{"status":"active"}}`)
	cases := []struct {
		name           string
		answer, verify json.RawMessage
		failure        runtime.FailureClass
	}{
		{"9109 refuses the credential", cloudflareRefusing(http.StatusForbidden, 9109, "Cannot use the access token from location: 192.0.2.1"), verifies, runtime.FailureClassCredential},
		{"10000 is a missing permission", cloudflareRefusing(http.StatusForbidden, 10000, "Authentication error"), verifies, runtime.FailureClassPermission},
		{"401 with a credential that verifies", cloudflareRefusing(http.StatusUnauthorized, 10000, "Authentication error"), verifies, runtime.FailureClassPermission},
		{"401 with a credential that does not", cloudflareRefusing(http.StatusUnauthorized, 10000, "Authentication error"), cloudflareRefusing(http.StatusUnauthorized, 1000, "Invalid API Token"), runtime.FailureClassCredential},
		{"expired token", cloudflareRefusing(http.StatusBadRequest, 6003, "Expired token"), verifies, runtime.FailureClassCredential},
		{"200 with success false is refused, unclassified", cloudflareRefusing(http.StatusOK, 81057, "Record already exists"), verifies, runtime.FailureClassUnclassified},
		{"a failure of its own refuses nothing", cloudflareRefusing(http.StatusInternalServerError, 10000, "Authentication error"), verifies, runtime.FailureClassUnclassified},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			e := newEstate(t, replies{"GET cloudflare.example.com/zones": c.answer, "GET cloudflare.example.com/user/tokens/verify": c.verify})
			_, err := e.controller().cloudflareZones(t.Context(), "")
			if failure, _ := runtime.Classify(err); err == nil || failure != c.failure {
				t.Errorf("%v: %q", err, failure)
			}
		})
	}
}

// cloudflareNormalization is the case file HQ's web reads too
// (hq/domains/control_plane/tests/test_names.py), so the
// controller and the web spell a record the same way.
const cloudflareNormalization = "testdata/cloudflare-normalization.json"

func TestNormalizationMatchesTheSharedCases(t *testing.T) {
	data, err := os.ReadFile(cloudflareNormalization)
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Case        string `json:"case"`
		RecordType  string `json:"record_type"`
		Name        string `json:"name"`
		Content     string `json:"content"`
		WantName    string `json:"want_name"`
		WantContent string `json:"want_content"`
	}
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases) == 0 {
		t.Fatal(cloudflareNormalization + " holds no cases")
	}
	for _, c := range cases {
		t.Run(c.Case, func(t *testing.T) {
			if got := hostname(c.Name); got != c.WantName {
				t.Errorf("hostname(%q) = %q, want %q", c.Name, got, c.WantName)
			}
			if got := normalizedRecordContent(c.RecordType, c.Content); got != c.WantContent {
				t.Errorf("normalizedRecordContent(%q, %q) = %q, want %q", c.RecordType, c.Content, got, c.WantContent)
			}
		})
	}
}

// The breakdowns HQ stores are the contract's AnalyticsRow dimensions, each
// asked for once in the query.
func TestAnalyticsDimensionsAreTheContracts(t *testing.T) {
	names := []string{}
	query := analyticsQuery()
	for _, dimension := range analyticsDimensions {
		names = append(names, string(dimension.name))
		if strings.Count(query, string(dimension.name)+": rumPageloadEventsAdaptiveGroups") != 1 || !strings.Contains(query, "date "+dimension.field+" }") {
			t.Errorf("%s is not asked for once", dimension.name)
		}
	}
	if want := slices.Sorted(slices.Values(api.MustWords("AnalyticsRow", "properties", "dimension", "enum"))); !slices.Equal(slices.Sorted(slices.Values(names)), want) {
		t.Errorf("dimensions %v, contract %v", names, want)
	}
}

func TestAnalyticsReadsRowsAndVitals(t *testing.T) {
	e := newEstate(t, replies{"POST cloudflare.example.com/graphql?account=acct&filter=map[date_geq:2030-03-16 date_leq:2030-03-16 siteTag:site]&vitalsFilter=map[date_geq:2030-03-16 date_leq:2030-03-16 siteTag:site]": json.RawMessage(`{"data":{"viewer":{"accounts":[{
		"path":[{"count":12,"sum":{"visits":9},"avg":{"sampleInterval":1.0},"dimensions":{"date":"2030-03-16","requestPath":"/"}},
			{"count":1,"sum":{"visits":1},"avg":{"sampleInterval":0},"dimensions":{"date":"2030-03-16","requestPath":"  "}}],
		"vitals":[{"count":3,"avg":{"sampleInterval":10.4},"sum":{"lcpGood":2,"lcpPoor":1},"dimensions":{"date":"2030-03-16"},
			"quantiles":{"largestContentfulPaintP75":1799500,"interactionToNextPaintP75":-1,"firstContentfulPaintP75":null,"timeToFirstByteP75":0,"cumulativeLayoutShiftP75":0.05}}]}]}}}`)})
	readings, err := e.controller().cloudflareAnalytics(t.Context(), []CloudflareAnalyticsSite{{SiteTag: "site", Host: "example.com", Account: "acct", ConnectionRef: "cloudflare"}}, nil, 1)
	if err != nil || len(readings.Sites) != 1 {
		t.Fatalf("%v %+v", err, readings)
	}
	if at := lacks("site", asJSON(json.RawMessage(`{"rows":[{"dimension":"path","value":"/","date":"2030-03-16","pageviews":12,"visits":9,"sample_interval":1}],
		"vitals":[{"largest_contentful_paint_ms":1800,"interaction_to_next_paint_ms":null,"first_contentful_paint_ms":null,"time_to_first_byte_ms":0,"cumulative_layout_shift":0.05,"sample_interval":10,"lcp_good":2,"lcp_poor":1}]}`)), asJSON(readings.Sites[0])); at != "" {
		t.Error(at)
	}
}

func TestRedirectHosts(t *testing.T) {
	got := expressionHosts(`(http.host eq "WWW.Example.com" or http.host in {"a.example" "*.b.example"}) and http.request.full_uri wildcard r"https://c.example/*"`)
	want := []string{"www.example.com", "a.example", "*.b.example", "c.example"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("expressionHosts = %v, want %v", got, want)
	}
	if host := targetHost("https://User@Example.com:8443/path"); host != "example.com" {
		t.Errorf("targetHost = %q", host)
	}
	if host := targetHost(`concat("https://dest.example", http.request.uri.path)`); host != "dest.example" {
		t.Errorf("targetHost of an expression = %q", host)
	}
}

// An account whose every Worker refuses its reading is refused parts on
// that account alone: the Workers another connection read still stand.
func TestAnAccountRefusingEveryWorkerKeepsAnothersWorkers(t *testing.T) {
	e := newEstate(t)
	e.held = supplied(append(e.held.All(), apiTokenConnection(runtime.ConnectionProviderCloudflareAPI, "example-refused", "https://cloudflare.example.com", "example-refused-token"))...)
	e.refuse = func(ask asked) bool {
		return ask.credential == "Bearer example-refused-token" && strings.HasSuffix(ask.request, "/script-settings")
	}
	report := e.read(runtime.ResourceKindCloudflareWorker)
	if !report.OK || len(report.Records) != 1 || report.Records[0].(runtime.CloudflareWorkerRecord).ConnectionRef != "cloudflare" {
		t.Fatalf("%+v", report)
	}
}
