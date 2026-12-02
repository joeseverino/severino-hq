package providers

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

const (
	rehearsedRevision = "0123456789abcdef0123456789abcdef01234567"
	rehearsedImage    = "ghcr.io/example/hq@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
	// named is the document's release and how its rehearsal ended.
	named = `"revision": "` + rehearsedRevision + `", "image": "` + rehearsedImage + `", "result": "fail"`
)

func rehearsalInventory(t *testing.T, body string) runtime.KindReport {
	t.Helper()
	path := filepath.Join(t.TempDir(), "rehearsal-pages.json")
	if err := os.WriteFile(path, []byte(body), 0o400); err != nil {
		t.Fatal(err)
	}
	kind := runtime.ResourceKindHostRehearsal
	declared := runtime.ControllerRegistry{Observations: map[string]string{string(kind): "host"}}
	controller := &Controller{Registry: New(runtime.Environment{RehearsalPages: path}, supplied(), &fakeHTTP{}), Declared: declared}
	inventory, err := controller.Inventory(t.Context(), runtime.SweepRead{Kinds: []runtime.ResourceKind{kind}})
	if err != nil {
		t.Fatal(err)
	}
	return inventory[string(kind)]
}

// The rehearsal's record, as root keeps it, is one record of its release
// with each check it ran, each page by path, the extensions composed, and
// what the rehearsal measured of its web container; a check, a page or an
// extension the contract does not admit is passed over.
func TestTheRehearsalsWalkIsOneRecordOfItsRelease(t *testing.T) {
	report := rehearsalInventory(t, `{`+named+`, `+
		`"checks": [{"name": "migrate", "outcome": "failed,3", "held": false}, {"name": "example", "outcome": "ok", "held": true}], `+
		`"extensions": [{"id": "example.notes", "version": "1.2.0"}, {"id": "an extension", "version": "1"}], `+
		`"memory_before": 104857600, "memory_peak": 209715200, "ready_ms": 2140, "pages": {`+
		`"/infrastructure/": {"status": 200, "queries": 40, "repeated_queries": 12, "rows": 6, "html_bytes": 51200, "row_html_bytes": 3000},`+
		`"/": {"status": 302, "queries": 3, "repeated_queries": 0, "rows": 0, "html_bytes": 0, "row_html_bytes": 0},`+
		`"/a page": {"status": 200, "queries": 1, "repeated_queries": 0, "rows": 0, "html_bytes": 1, "row_html_bytes": 0}}}`)

	want := []any{runtime.HostRehearsalRecord{Revision: rehearsedRevision, Image: rehearsedImage, Result: runtime.Fail,
		Checks: []runtime.HostRehearsalRehearsedCheck{{Name: runtime.Migrate, Outcome: "failed,3"}}, Pages: []runtime.HostRehearsalRehearsedPage{
			{Page: "/", Status: 302, Queries: 3},
			{Page: "/infrastructure/", Status: 200, Queries: 40, RepeatedQueries: 12, Rows: 6, HTMLBytes: 51200, RowHTMLBytes: 3000},
		}, Extensions: []runtime.HostRehearsalComposedExtension{{ID: "example.notes", Version: "1.2.0"}},
		MemoryBefore: 104857600, MemoryPeak: 209715200, ReadyMs: 2140}}
	if !report.OK || !reflect.DeepEqual(report.Records, want) {
		t.Errorf("%+v, want %+v", report, want)
	}
}

// A walk that read nothing says why; a document that names no release or
// result, or is not the rehearsal's, is a failed read that leaves the last
// one standing.
func TestARehearsalNamesItsReleaseOrFails(t *testing.T) {
	unread := rehearsalInventory(t, `{`+named+`, "pages": {}, "unread": "no active operator to sign in as"}`)
	want := []any{runtime.HostRehearsalRecord{Revision: rehearsedRevision, Image: rehearsedImage, Result: runtime.Fail,
		Reason: "no active operator to sign in as", Pages: []runtime.HostRehearsalRehearsedPage{}}}
	if !unread.OK || !reflect.DeepEqual(unread.Records, want) {
		t.Errorf("%+v", unread)
	}
	for name, body := range map[string]string{
		"no revision":  `{"revision": "", "image": "` + rehearsedImage + `", "result": "pass", "pages": {}}`,
		"no image":     `{"revision": "` + rehearsedRevision + `", "image": "example", "result": "pass", "pages": {}}`,
		"no result":    `{"revision": "` + rehearsedRevision + `", "image": "` + rehearsedImage + `", "result": "", "pages": {}}`,
		"not the walk": `{` + named + `, "pages": {}, "host": "example"}`,
	} {
		t.Run(name, func(t *testing.T) {
			if report := rehearsalInventory(t, body); report.OK || len(report.Records) != 0 {
				t.Errorf("%+v", report)
			}
		})
	}
}
