package providers

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"slices"
	"strings"
	"syscall"
	"time"
	// A feed names its events' zones by IANA name, and the image carries no
	// zone database of its own.
	_ "time/tzdata"

	"github.com/emersion/go-ical"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/internal/bounded"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// The calendars an operator subscribed to, each read from its feed's address,
// which HQ's web sealed to this controller and never reads back. The address
// carries the feed's own token, so it is opened here, learned by the mask, and
// never logged or reported; a failure is said without it.
//
// Security: the address is an operator's, and the read reaches only public
// addresses (calendarPublic), so a subscription cannot turn the controller
// on this host, the LAN or the tailnet, a redirect or a name that resolves
// there included. What a feed may hand back is bounded: its bytes
// (calendarFeedBytes), the events kept of it (calendarFeedEvents), the
// occurrences one repeating event yields (calendarOccurrences) and each
// field's length, from the record's schema. A feed is parsed, never run: an
// event becomes a record of plain fields, and its link is kept only when it is
// http(s).

const (
	// calendarAddressSlot is where a subscription's address is sealed on its
	// record (provider_adapters.calendar.ADDRESS_SLOT).
	calendarAddressSlot = "calendar:address"
	// calendarFeedBytes is the most of a feed read; a feed past it is refused.
	calendarFeedBytes = 8 << 20
	// calendarRedirects is how many redirects a feed's address may take.
	calendarRedirects = 3
	// calendarOccurrences is the most occurrences one repeating event yields.
	calendarOccurrences = 400
	// calendarBehind and calendarAhead bound the days a repeating event is
	// expanded over, and the events kept: what has ended before the first is
	// HQ's to keep already.
	calendarBehind = 31 * 24 * time.Hour
	calendarAhead  = 366 * 24 * time.Hour
	calendarDay    = "20060102"
	calendarLocal  = "20060102T150405"
)

var (
	calendarFeedEvents = api.MustLimit("CalendarFeedEvents", "maximum")
	calendarTitle      = api.MustLimit("CalendarFeedRecord", "properties", "title", "maxLength")
	calendarLocation   = api.MustLimit("CalendarFeedRecord", "properties", "location", "maxLength")
	calendarURL        = api.MustLimit("CalendarFeedRecord", "properties", "url", "maxLength")
	calendarUID        = api.MustLimit("CalendarFeedRecord", "properties", "uid", "maxLength")
	calendarTailnet    = api.MustPrefixes("TailnetRange", "enum")
)

func (r *Registry) admitCalendarFeeds() {
	read(r, runtime.ResourceKindCalendarFeed, r.calendarFeeds)
	// Read with no connection: the subscriptions HQ names are the source.
	r.readsOnlyHeld(runtime.ResourceKindCalendarFeed, func() bool { return len(r.Feeds.Feeds) > 0 })
}

// calendarFeeds reads every feed the plan names, when the plan says they are
// due. A feed that cannot be read is refused on its own, by its record's key,
// and HQ keeps its last events; the rest are read.
func (r *Registry) calendarFeeds(ctx context.Context) ([]runtime.CalendarFeedRecord, error) {
	plan := r.Feeds
	if !plan.Due || len(plan.Feeds) == 0 {
		return nil, errCarried
	}
	now := r.Now()
	records := []runtime.CalendarFeedRecord{}
	for _, feed := range plan.Feeds {
		found, err := r.calendarFeed(ctx, feed, now)
		if err != nil {
			refuse(ctx, runtime.PartWhole, "", feed.Key, err)
			continue
		}
		records = append(records, found...)
	}
	return records, nil
}

func (r *Registry) calendarFeed(ctx context.Context, feed runtime.CalendarFeed, now time.Time) ([]runtime.CalendarFeedRecord, error) {
	if r.Opener == nil {
		return nil, &ProviderError{Message: "this run has no sealing key, so the feed's address cannot be unsealed"}
	}
	address, err := r.Opener.Open(feed.Address, feed.Key, calendarAddressSlot)
	if err != nil {
		return nil, &ProviderError{Message: "the feed's address could not be opened"}
	}
	fetch := r.FeedFetch
	if fetch == nil {
		fetch = fetchFeed
	}
	body, err := fetch(ctx, string(address), calendarFeedBytes)
	if err != nil {
		return nil, err
	}
	calendar, err := ical.NewDecoder(bytes.NewReader(body)).Decode()
	if err != nil {
		return nil, &ProviderError{Message: "the feed is not an iCalendar document"}
	}
	return calendarRecords(feed.Key, calendar, now), nil
}

// fetchFeed GETs a feed of at most limit bytes from a public address. The
// error never carries the address, which holds the feed's token.
func fetchFeed(ctx context.Context, address string, limit int64) ([]byte, error) {
	parsed, err := url.Parse(address)
	if err != nil || parsed.Scheme != "https" || parsed.Hostname() == "" || parsed.User != nil {
		return nil, &ProviderError{Message: "the feed's address is not an https address", Failure: runtime.FailureClassAddress}
	}
	dialer := &net.Dialer{Timeout: runtime.DefaultRequestTimeout, Control: calendarPublic}
	transport := &http.Transport{DialContext: dialer.DialContext, ForceAttemptHTTP2: true, TLSHandshakeTimeout: runtime.DefaultRequestTimeout}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: runtime.DefaultRequestTimeout, CheckRedirect: func(next *http.Request, via []*http.Request) error {
		if len(via) > calendarRedirects || next.URL.Scheme != "https" {
			return errCalendarRedirect
		}
		return nil
	}}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, parsed.String(), http.NoBody)
	if err != nil {
		return nil, &ProviderError{Message: "the feed's address is not valid", Failure: runtime.FailureClassAddress}
	}
	request.Header.Set("User-Agent", nwsUserAgent)
	request.Header.Set("Accept", "text/calendar")
	response, err := client.Do(request)
	if err != nil {
		switch {
		case errors.Is(err, errCalendarPrivate):
			return nil, &ProviderError{Message: "the feed's address is not a public one", Failure: runtime.FailureClassAddress}
		case errors.Is(err, errCalendarRedirect):
			return nil, &ProviderError{Message: "the feed redirected to an address that is not https, or too often", Failure: runtime.FailureClassAddress}
		}
		var netErr net.Error
		if errors.As(err, &netErr) && netErr.Timeout() {
			return nil, &ProviderError{Message: "the feed did not answer in time", Failure: runtime.FailureClassNetwork}
		}
		return nil, &ProviderError{Message: "the feed could not be reached", Failure: runtime.FailureClassNetwork}
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return nil, runtime.HTTPRefusal(response.StatusCode)
	}
	data, err := bounded.Read(response.Body, limit, &ProviderError{Message: fmt.Sprintf("the feed is over %d MB", limit>>20)})
	if larger, ok := errors.AsType[*ProviderError](err); ok {
		return nil, larger
	}
	if err != nil {
		return nil, &ProviderError{Message: "the feed could not be read", Failure: runtime.FailureClassNetwork}
	}
	return data, nil
}

var (
	errCalendarPrivate  = errors.New("not a public address")
	errCalendarRedirect = errors.New("a redirect a feed may not take")
)

// calendarPublic refuses a connection to any address that is not public: the
// check runs on the address dialed, after the name resolved, so neither a
// name pointing inward nor a redirect reaches this host, the LAN or the tailnet.
func calendarPublic(_, address string, _ syscall.RawConn) error {
	found, err := netip.ParseAddrPort(address)
	if err != nil {
		return errCalendarPrivate
	}
	ip := found.Addr().Unmap()
	if !ip.IsGlobalUnicast() || ip.IsPrivate() || slices.ContainsFunc(calendarTailnet, func(p netip.Prefix) bool { return p.Contains(ip) }) {
		return errCalendarPrivate
	}
	return nil
}

// calendarEvent is one event as a record will say it, before the feed's
// whole list is cut to what is kept.
type calendarEvent struct {
	record runtime.CalendarFeedRecord
	start  time.Time
	end    time.Time
}

// calendarRecords is each event of a feed touching the days from
// calendarBehind before now on, each occurrence of a repeating one up to
// calendarAhead after now, nearest first and cut to calendarFeedEvents. A
// cancelled event, or one that names no start, is left out.
func calendarRecords(key string, calendar *ical.Calendar, now time.Time) []runtime.CalendarFeedRecord {
	from, until := now.Add(-calendarBehind), now.Add(calendarAhead)
	events := calendar.Events()
	// The occurrences a feed states on their own (RECURRENCE-ID), which
	// replace what its rule would yield.
	moved := map[string]bool{}
	for _, event := range events {
		if id := event.Props.Get(ical.PropRecurrenceID); id != nil {
			moved[calendarUIDOf(event)+"|"+calendarStamp(id)] = true
		}
	}
	found := []calendarEvent{}
	for _, event := range events {
		uid := calendarUIDOf(event)
		status, _ := event.Status()
		start := event.Props.Get(ical.PropDateTimeStart)
		if uid == "" || start == nil || status == ical.EventCancelled {
			continue
		}
		begins, allDay, err := calendarTime(start)
		if err != nil {
			continue
		}
		ends, err := calendarEnd(event, begins, allDay)
		if err != nil {
			continue
		}
		base := runtime.CalendarFeedRecord{
			Subscription: key,
			UID:          uid,
			Title:        calendarText(event, ical.PropSummary, calendarTitle),
			Location:     calendarText(event, ical.PropLocation, calendarLocation),
			URL:          calendarLink(event),
		}
		if id := event.Props.Get(ical.PropRecurrenceID); id != nil {
			base.Occurrence = calendarStamp(id)
			found = append(found, calendarOccurrence(base, start, begins, ends, allDay))
			continue
		}
		set, err := event.RecurrenceSet(begins.Location())
		if err != nil || set == nil {
			found = append(found, calendarOccurrence(base, start, begins, ends, allDay))
			continue
		}
		length := ends.Sub(begins)
		for _, at := range calendarBetween(set.Iterator(), from.Add(-length), until) {
			record := base
			record.Occurrence = calendarFormat(at, start, allDay)
			if moved[uid+"|"+record.Occurrence] {
				continue
			}
			found = append(found, calendarOccurrence(record, start, at, at.Add(length), allDay))
		}
	}
	found = slices.DeleteFunc(found, func(event calendarEvent) bool { return !event.end.After(from) })
	// The nearest first: what is happening or next, then further out.
	slices.SortStableFunc(found, func(a, b calendarEvent) int {
		return cmp.Compare(calendarDistance(a, now), calendarDistance(b, now))
	})
	found = found[:min(len(found), calendarFeedEvents)]
	slices.SortStableFunc(found, func(a, b calendarEvent) int { return a.start.Compare(b.start) })
	records := make([]runtime.CalendarFeedRecord, len(found))
	for i, event := range found {
		records[i] = event.record
	}
	return records
}

// calendarBetween is each start a rule yields before until, at most
// calendarOccurrences of them from from on.
func calendarBetween(next func() (time.Time, bool), from, until time.Time) []time.Time {
	found := []time.Time{}
	for at, ok := next(); ok && at.Before(until) && len(found) < calendarOccurrences; at, ok = next() {
		if at.After(from) {
			found = append(found, at)
		}
	}
	return found
}

func calendarDistance(event calendarEvent, now time.Time) time.Duration {
	if event.start.Before(now) && event.end.After(now) {
		return 0
	}
	return min(event.start.Sub(now).Abs(), event.end.Sub(now).Abs())
}

func calendarOccurrence(record runtime.CalendarFeedRecord, start *ical.Prop, begins, ends time.Time, allDay bool) calendarEvent {
	record.Starts = calendarFormat(begins, start, allDay)
	if ends.After(begins) && (!allDay || ends.Sub(begins) > 24*time.Hour) {
		record.Ends = calendarFormat(ends, start, allDay)
	}
	return calendarEvent{record: record, start: begins, end: ends}
}

// calendarTime reads a start: a day, a moment, or a wall-clock time with no
// zone, which reads as UTC so its clock is kept as written. A zone this
// controller does not know is read the same way.
func calendarTime(prop *ical.Prop) (time.Time, bool, error) {
	allDay := prop.ValueType() == ical.ValueDate || len(prop.Value) == len(calendarDay)
	at, err := prop.DateTime(time.UTC)
	if err != nil && prop.Params.Get(ical.PropTimezoneID) != "" {
		at, err = time.ParseInLocation(calendarLocal, prop.Value, time.UTC)
	}
	return at, allDay, err
}

// calendarEnd is when an event ends, exclusive: its DTEND, its start plus its
// DURATION, else a day after an all-day start and its start for a moment.
func calendarEnd(event ical.Event, begins time.Time, allDay bool) (time.Time, error) {
	if end := event.Props.Get(ical.PropDateTimeEnd); end != nil {
		at, _, err := calendarTime(end)
		return at, err
	}
	if duration := event.Props.Get(ical.PropDuration); duration != nil {
		length, err := duration.Duration()
		return begins.Add(length), err
	}
	if allDay {
		return begins.AddDate(0, 0, 1), nil
	}
	return begins, nil
}

// calendarFormat says a time as the record takes it: a day, a moment in UTC,
// or a wall-clock time with no zone, as the event's start was written.
func calendarFormat(at time.Time, start *ical.Prop, allDay bool) string {
	switch {
	case allDay:
		return at.Format(time.DateOnly)
	case strings.HasSuffix(start.Value, "Z") || start.Params.Get(ical.PropTimezoneID) != "":
		return at.UTC().Format("2006-01-02T15:04:05Z")
	default:
		return at.Format("2006-01-02T15:04:05")
	}
}

// calendarStamp is a RECURRENCE-ID as the record's occurrence says it.
func calendarStamp(prop *ical.Prop) string {
	at, allDay, err := calendarTime(prop)
	if err != nil {
		return ""
	}
	return calendarFormat(at, prop, allDay)
}

// calendarUIDOf is an event's UID, or a digest of it past the record's
// length, so two long UIDs never meet in one cut.
func calendarUIDOf(event ical.Event) string {
	uid, _ := event.Props.Text(ical.PropUID)
	uid = strings.TrimSpace(uid)
	if len(uid) > calendarUID {
		sum := sha256.Sum256([]byte(uid))
		return hex.EncodeToString(sum[:])
	}
	return uid
}

func calendarText(event ical.Event, name string, limit int) string {
	text, _ := event.Props.Text(name)
	return runtime.Clip(strings.TrimSpace(text), limit)
}

// calendarLink is an event's URL when it is an http(s) address that fits the
// record; anything else is no link.
func calendarLink(event ical.Event) string {
	prop := event.Props.Get(ical.PropURL)
	if prop == nil || len(prop.Value) > calendarURL {
		return ""
	}
	link, err := url.Parse(strings.TrimSpace(prop.Value))
	if err != nil || (link.Scheme != "http" && link.Scheme != "https") || link.Hostname() == "" {
		return ""
	}
	return link.String()
}
