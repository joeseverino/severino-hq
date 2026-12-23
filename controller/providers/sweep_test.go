package providers

import (
	"encoding/json"
	"net/url"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// A sweep of every kind asks each provider for each thing once, whichever of
// its kinds need it. GitHub's allowance is what changes as the sweep spends it.
func TestASweepAsksForEachThingOnce(t *testing.T) {
	e := newEstate(t)
	c := e.controller()
	sweep, done := c.BeginSnapshot(t.Context())
	defer done()
	found, err := c.Inventory(sweep, runtime.SweepRead{EveryKind: true})
	if err != nil {
		t.Fatal(err)
	}
	for kind, report := range found {
		if !report.OK || report.Unconnected {
			t.Errorf("%s is not read: %+v", kind, report)
		}
	}
	times := map[[2]string]int{}
	for _, ask := range e.asked {
		times[[2]string{ask.request, ask.sent}]++
	}
	for ask, asked := range times {
		if asked > 1 && !strings.HasSuffix(ask[0], "/rate_limit") {
			t.Errorf("asked %d times: %q", asked, ask)
		}
	}
}

// queryLog is the one list read as a window onto its newest entries, whose
// record says how many hours it covers.
const queryLog = "GET adguard.example.com/control/querylog"

// A list is read past a page holding nothing HQ reads, and one with no end is
// refused, never taken for the pages read so far.
func TestAListIsReadToItsEnd(t *testing.T) {
	for provider, group := range newEstate(t).groups() {
		t.Run(provider, func(t *testing.T) {
			t.Parallel()
			e := newEstate(t)
			good := e.sweep(group, nil)
			lists := map[string]bool{}
			for _, request := range e.requests() {
				if list, _, paged := pageOf(request); paged {
					lists[list] = true
				}
			}
			for list := range lists {
				got := pagedEstate(t, list, false).sweep(group, nil)
				for _, s := range group {
					if !s.tally && !reflect.DeepEqual(got[s.name], good[s.name]) {
						t.Errorf("%s is not read past its first page: %+v", list, got[s.name])
					}
				}
				said := list == queryLog
				for name, read := range pagedEstate(t, list, true).sweep(group, nil) {
					said = said || len(read.told(good[name])) > 0
				}
				if !said {
					t.Errorf("%s never ends, and nothing says so", list)
				}
			}
		})
	}
}

// pagedEstate is an estate one of whose lists has another page after its
// first, or after every one.
func pagedEstate(t *testing.T, list string, endless bool) *estate {
	t.Helper()
	e := newEstate(t)
	var more []byte
	e.paged = func(request string, given []byte) []byte {
		if at, page, _ := pageOf(request); at != list || !endless && page != "" && page != "1" {
			return given
		}
		if more == nil {
			more = morePages(t, list, given, endless)
		}
		return more
	}
	return e
}

// pageOf is the list a request reads a page of, and the page it names: the
// first of a list paged by a cursor has none.
func pageOf(request string) (list, page string, paged bool) {
	list, query, _ := strings.Cut(request, "?")
	asked, _ := url.ParseQuery(query)
	for _, name := range []string{"page", "cursor", "continuation-token", "older_than"} {
		if asked.Has(name) {
			return list, asked.Get(name), true
		}
	}
	return list, "", list == queryLog || asked.Has("list-type") && !asked.Has("max-keys") || strings.HasSuffix(list, "/registrations")
}

// morePages is a page its provider says another follows: full of what the
// estate gave for a list with no end, and otherwise of nothing HQ reads.
func morePages(t *testing.T, list string, given []byte, endless bool) []byte {
	t.Helper()
	if strings.Contains(list, " r2.") {
		return []byte("<ListBucketResult><IsTruncated>true</IsTruncated><NextContinuationToken>next</NextContinuationToken></ListBucketResult>")
	}
	var page any
	if err := json.Unmarshal(given, &page); err != nil {
		t.Fatal(err)
	}
	size := githubListPage
	if list == queryLog {
		size = adguardQueryPage
	}
	full := func(items any, unread Object) []any {
		if item := items.([]any)[0]; endless {
			return slices.Repeat([]any{item}, size)
		}
		return slices.Repeat([]any{unread}, size)
	}
	switch page := page.(type) {
	case []any: // GitHub's installations, each of which HQ reads
		if endless {
			given, _ = json.Marshal(full(page, nil))
		}
		return given
	case map[string]any:
		switch {
		case page["repositories"] != nil:
			page["repositories"] = full(page["repositories"], Object{"full_name": ""})
		case page["data"] != nil:
			page["data"] = full(page["data"], Object{"time": page["oldest"], "question": Object{"name": "elsewhere.example.net"}})
		default:
			page["result_info"] = Object{"total_pages": 1_000_000, "cursor": "next"}
			if !endless {
				page["result"] = []any{}
			}
		}
	}
	given, _ = json.Marshal(page)
	return given
}
