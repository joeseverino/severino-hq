package providers

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// fakeOpener opens each sealed value it holds, for the record and slot it was sealed to.
type fakeOpener map[string]string

func (o fakeOpener) Open(sealed, resourceKey, slot string) ([]byte, error) {
	plaintext, ok := o[sealed+"|"+resourceKey+"|"+slot]
	if !ok {
		return nil, errors.New("not sealed for this place")
	}
	return []byte(plaintext), nil
}

// One feed refused, or sealed for another record, leaves the others read, and
// no refusal names a feed's address, which holds its token.
func TestCalendarFeedYieldsEachEventItLists(t *testing.T) {
	feed, err := os.ReadFile("testdata/calendar/feed.ics")
	if err != nil {
		t.Fatal(err)
	}
	e := newEstate(t)
	e.answers["GET feeds.example.com/school.ics?token=secret-a"] = feed
	e.answers["GET feeds.example.com/team.ics?token=secret-b"] = []byte(`{"$status":403}`)
	c := e.controller()
	c.Now = func() time.Time { return time.Date(2026, 12, 5, 12, 0, 0, 0, time.UTC) }
	c.Opener = fakeOpener{
		"sealed-a|feed-school|" + calendarAddressSlot: "https://feeds.example.com/school.ics?token=secret-a",
		"sealed-b|feed-team|" + calendarAddressSlot:   "https://feeds.example.com/team.ics?token=secret-b",
	}
	c = NewController(c.Registry, runtime.ControllerRegistry{CalendarFeeds: runtime.CalendarFeedsPlan{Due: true, Feeds: []runtime.CalendarFeed{
		{Key: "feed-school", Address: "sealed-a"}, {Key: "feed-team", Address: "sealed-b"}, {Key: "feed-moved", Address: "sealed-a"},
	}}})
	report := c.readKind(t.Context(), c.readers[string(runtime.ResourceKindCalendarFeed)])
	if !report.OK || report.Carried || len(report.RefusedParts) != 2 || report.RefusedParts[0].Scope != "feed-team" || report.RefusedParts[1].Scope != "feed-moved" {
		t.Fatalf("report %+v", report)
	}
	for _, part := range report.RefusedParts {
		if said := part.Reason + part.Detail; strings.Contains(said, "secret") || strings.Contains(said, "feeds.example.com") {
			t.Errorf("%s's refusal names its address: %s", part.Scope, said)
		}
	}
	type said struct{ uid, occurrence, starts, ends, url string }
	got := []said{}
	for _, record := range report.Records {
		event := record.(runtime.CalendarFeedRecord)
		if event.Subscription != "feed-school" {
			t.Errorf("%s is filed under %q", event.UID, event.Subscription)
		}
		got = append(got, said{event.UID, event.Occurrence, event.Starts, event.Ends, event.URL})
	}
	want := []said{
		// A weekly event yields each occurrence but the one it excludes
		// and the one it moved, which it lists on its own.
		{"event-weekly-6@example.com", "2026-12-07T14:00:00Z", "2026-12-07T14:00:00Z", "2026-12-07T15:00:00Z", ""},
		// An all-day event on one day has no end; its link is kept.
		{"event-assignment-1@example.com", "", "2026-12-10", "", "https://lms.example.com/courses/101/assignments/1"},
		// A link that is not http(s) is no link.
		{"event-exam-2@example.com", "", "2026-12-12T15:00:00Z", "2026-12-12T17:00:00Z", ""},
		// A zoned time is said in UTC.
		{"event-zoned-3@example.com", "", "2026-12-14T14:00:00Z", "2026-12-14T15:00:00Z", ""},
		// A floating time keeps its clock, with no zone, and its duration.
		{"event-floating-4@example.com", "", "2026-12-15T08:00:00", "2026-12-15T08:30:00", ""},
		{"event-weekly-6@example.com", "2026-12-21T14:00:00Z", "2026-12-22T14:00:00Z", "2026-12-22T15:00:00Z", ""},
		{"event-weekly-6@example.com", "2026-12-28T14:00:00Z", "2026-12-28T14:00:00Z", "2026-12-28T15:00:00Z", ""},
	}
	// A cancelled event, one with no UID and one long past are left out.
	if !slices.Equal(got, want) {
		t.Errorf("records\n got %+v\nwant %+v", got, want)
	}
}

// A feed is fetched when its plan says it is due, and otherwise carried.
func TestCalendarFeedIsCarriedUntilDue(t *testing.T) {
	for _, plan := range []runtime.CalendarFeedsPlan{{Feeds: []runtime.CalendarFeed{{Key: "feed-school", Address: "sealed"}}}, {Due: true}} {
		e := newEstate(t)
		c := NewController(e.controller().Registry, runtime.ControllerRegistry{CalendarFeeds: plan})
		report := c.readKind(t.Context(), c.readers[string(runtime.ResourceKindCalendarFeed)])
		if !report.OK || !report.Carried || len(report.Records) != 0 || len(e.requests()) != 0 {
			t.Errorf("%+v: %+v, asked %v", plan, report, e.requests())
		}
	}
}

func TestCalendarFeedReachesOnlyPublicAddresses(t *testing.T) {
	server := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("a feed on loopback was read")
	}))
	defer server.Close()
	if _, err := fetchFeed(t.Context(), server.URL+"/feed.ics?token=x", calendarFeedBytes); err == nil || !strings.Contains(err.Error(), "not a public one") {
		t.Errorf("loopback: %v", err)
	}
	for _, address := range []string{"10.1.2.3:443", "172.16.4.2:443", "100.101.102.103:443", "169.254.169.254:80", "[::1]:443", "[fe80::1]:443", "[fd7a:115c:a1e0::1]:443", "[::ffff:127.0.0.1]:443"} {
		if calendarPublic("tcp", address, nil) == nil {
			t.Errorf("%s was let through", address)
		}
	}
	if err := calendarPublic("tcp", "203.0.113.7:443", nil); err != nil {
		t.Errorf("a public address was refused: %v", err)
	}
	if _, err := fetchFeed(t.Context(), "http://feeds.example.com/a.ics", calendarFeedBytes); err == nil {
		t.Error("a plain http address was fetched")
	}
}
