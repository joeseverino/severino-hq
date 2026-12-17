package providers

import (
	"net/http"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// githubDelivery is one item of GitHub's delivery log, in the shape its
// description gives hook-delivery-item, delivered at the given second of one
// minute.
func githubDelivery(id, code, second int) string {
	return `{"id":` + strconv.Itoa(id) + `,"guid":"0b989ba4-242f-11e5-81e1-` + strconv.Itoa(100000000000+id) + `","delivered_at":"2030-01-01T00:00:` + strconv.Itoa(10+second) + `Z","redelivery":false,"duration":0.27,"status":"Accepted","status_code":` + strconv.Itoa(code) + `,"event":"push","action":null,"installation_id":7,"repository_id":42,"throttled_at":null}`
}

const githubDeliveriesRoute = githubFakeAPI + " /app/hook/deliveries?per_page=100"

// The webhook's reading is the App's subscribed events and owner, and every
// attempt its delivery log holds back to the newest HQ held, followed page
// by page through the log's Link cursor, all read under the App's JWT and
// none under an installation token.
func TestTheWebhookReadingPagesTheDeliveryLogBackToWhatHQHeld(t *testing.T) {
	for _, test := range []struct {
		name  string
		since string
		ids   []int
	}{
		{"none held reads the whole log", "", []int{5, 4, 3, 2, 1}},
		{"one held stops at it, the same second's kept", "2030-01-01T00:00:13Z", []int{5, 4, 3}},
		{"nothing new keeps the newest alone", "2030-01-01T00:00:16Z", nil},
	} {
		t.Run(test.name, func(t *testing.T) {
			h := newGitHubHarness(t, map[string]string{
				githubFakeAPI + " /app":                `{"slug":"hq-example","owner":{"login":"example","type":"Organization"},"events":["push","workflow_run"]}`,
				githubDeliveriesRoute:                  `[` + githubDelivery(5, 202, 5) + `,` + githubDelivery(4, 502, 4) + `,` + githubDelivery(3, 202, 3) + `]`,
				githubDeliveriesRoute + "&cursor=v1_2": `[` + githubDelivery(2, 202, 2) + `,` + githubDelivery(1, 202, 1) + `]`,
			}, runtime.Environment{})
			h.headers[githubDeliveriesRoute] = map[string]string{"Link": `<https://api.github.com/app/hook/deliveries?per_page=100&cursor=v1_2>; rel="next"`}
			h.r.Webhook = runtime.GitHubWebhookPlan{Since: test.since}
			controller := NewController(h.r, runtime.ControllerRegistry{GithubWebhook: h.r.Webhook})
			report := controller.readKind(t.Context(), h.r.readers[string(runtime.ResourceKindGitHubWebhook)])
			if !report.OK || len(report.Records) != 1 {
				t.Fatalf("report %+v", report)
			}
			record := report.Records[0].(runtime.GitHubWebhookRecord)
			if record.App != "hq-example" || record.Owner != "example" || !record.Organization || !slices.Equal(record.Events, []string{"push", "workflow_run"}) {
				t.Errorf("record %+v", record)
			}
			var ids []int
			for _, delivery := range record.Deliveries {
				ids = append(ids, delivery.ID)
			}
			if !slices.Equal(ids, test.ids) {
				t.Errorf("deliveries %v, want %v", ids, test.ids)
			}
			if record.Newest.ID != 5 || !strings.HasPrefix(record.Newest.GUID, "0b989ba4-") || record.Newest.StatusCode != http.StatusAccepted {
				t.Errorf("newest %+v", record.Newest)
			}
			if h.minted() != 0 {
				t.Errorf("minted %d installation tokens", h.minted())
			}
		})
	}
}

// Each attempt HQ's plan names is redelivered under the App's JWT, by the id
// GitHub's log gave it, and one GitHub refuses leaves the reading standing.
func TestTheWebhookReadingRedeliversWhatThePlanNames(t *testing.T) {
	h := newGitHubHarness(t, map[string]string{
		githubFakeAPI + " /app": `{"slug":"hq-example","owner":{"login":"example","type":"User"},"events":["push"]}`,
		githubDeliveriesRoute:   `[` + githubDelivery(9, 202, 1) + `]`,
	}, runtime.Environment{})
	h.status[githubFakeAPI+" /app/hook/deliveries/8/attempts"] = http.StatusUnprocessableEntity
	h.r.Webhook = runtime.GitHubWebhookPlan{Redeliver: []int{7, 8}}
	controller := NewController(h.r, runtime.ControllerRegistry{GithubWebhook: h.r.Webhook})
	report := controller.readKind(t.Context(), h.r.readers[string(runtime.ResourceKindGitHubWebhook)])
	if !report.OK {
		t.Fatalf("report %+v", report)
	}
	var redelivered []string
	for _, call := range h.calls {
		if call.method == http.MethodPost {
			redelivered = append(redelivered, call.path)
			if !strings.HasPrefix(call.auth, "Bearer ey") {
				t.Errorf("%s sent under %q, not the App's JWT", call.path, call.auth)
			}
		}
	}
	if !slices.Equal(redelivered, []string{"/app/hook/deliveries/7/attempts", "/app/hook/deliveries/8/attempts"}) {
		t.Errorf("redelivered %v", redelivered)
	}
}
