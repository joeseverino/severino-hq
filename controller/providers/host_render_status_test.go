package providers

import (
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secretstatus"
)

const renderStatusFailed = `{"schema_version":1,` +
	`"last_attempt":{"at":"2026-01-02T00:00:00Z","outcome":"failed","failure":"connect_denied"},` +
	`"last_success":{"at":"2026-01-01T00:00:00Z","rendered_at":"2025-12-31T23:00:00Z","content_version":42,` +
	`"counts":{"items_read":20,"connections":9,"app_variables":31,"identities":2,"signing_keys":1}},` +
	`"connect":{"read_at":"2026-01-02T00:00:00Z","version":"1.8.1","dependencies":[{"service":"sync","status":"TOKEN_NEEDED"}]}}`

func writeRenderStatus(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "status.json")
	if err := os.WriteFile(path, []byte(body), 0o400); err != nil {
		t.Fatal(err)
	}
	return path
}

func renderStatus(t *testing.T, configured string) []runtime.HostRenderStatusRecord {
	t.Helper()
	records, err := New(runtime.Environment{RenderStatus: configured}, supplied(), &fakeHTTP{}).hostRenderStatus(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	return records
}

func TestHostRenderStatusReadingIsTheRenderersOwnDocument(t *testing.T) {
	records := renderStatus(t, "example="+writeRenderStatus(t, renderStatusFailed))

	// What HQ receives: the renderer's name, the read's state and the document,
	// whose own version HQ has no use for.
	document := strings.Replace(renderStatusFailed, `"schema_version":1,`, "", 1)
	sentAs(t, records, `[{"renderer":"example","state":"read","status":`+document+`}]`)
}

func TestHostRenderStatusReportsADocumentItCannotReadAsARecord(t *testing.T) {
	directory := t.TempDir()
	cases := []struct {
		name, path string
		reason     runtime.HostRenderStatusRecordReason
	}{
		{"no document", filepath.Join(directory, "absent.json"), "missing"},
		{"a directory where the document is", directory, "unreadable"},
		{"a member the type does not name", writeRenderStatus(t, `{"schema_version":1,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"},"vault":"example"}`), "invalid"},
		{"another schema version", writeRenderStatus(t, `{"schema_version":2,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"}}`), "invalid"},
		{"a sentence where a word belongs", writeRenderStatus(t, `{"schema_version":1,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"failed","failure":"it broke badly"}}`), "invalid"},
		{"not JSON", writeRenderStatus(t, "status: fine\n"), "invalid"},
		{"more than a status document holds", writeRenderStatus(t, strings.Repeat(" ", secretstatus.MaxBytes+1)), "oversized"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			want := runtime.HostRenderStatusRecord{Renderer: "example", State: "unreadable", Reason: c.reason}
			if records := renderStatus(t, "example="+c.path); !reflect.DeepEqual(records, []runtime.HostRenderStatusRecord{want}) {
				t.Fatalf("got %+v", records)
			}
		})
	}
}

func TestHostRenderStatusReadsEveryConfiguredDocument(t *testing.T) {
	healthy := writeRenderStatus(t, `{"schema_version":1,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"rendered"}}`)
	absent := filepath.Join(t.TempDir(), "absent.json")

	records := renderStatus(t, "example="+healthy+",other-apps="+absent)

	if len(records) != 2 {
		t.Fatalf("got %+v", records)
	}
	first, second := records[0], records[1]
	if first.Renderer != "example" || first.State != "read" || first.Status.LastAttempt.Outcome != "rendered" {
		t.Errorf("first: %+v", first)
	}
	if second != (runtime.HostRenderStatusRecord{Renderer: "other-apps", State: "unreadable", Reason: "missing"}) {
		t.Errorf("second: %+v", second)
	}
}

func TestHostRenderStatusRefusesAListItCannotName(t *testing.T) {
	path := writeRenderStatus(t, `{}`)
	for name, configured := range map[string]string{
		"nothing configured": "",
		"a path alone":       path,
		"a name alone":       "example=",
		"a path as the name": "/run/example=" + path,
		"a name twice":       "example=" + path + ",example=" + path,
		"an empty entry":     "example=" + path + ",",
	} {
		t.Run(name, func(t *testing.T) {
			records, err := New(runtime.Environment{RenderStatus: configured}, supplied(), &fakeHTTP{}).hostRenderStatus(t.Context())
			if err == nil || records != nil {
				t.Fatalf("got %v %v", records, err)
			}
			if strings.Contains(err.Error(), path) {
				t.Fatalf("the refusal names a path: %v", err)
			}
		})
	}
}

func TestHostRenderStatusIsReadOnlyWhereTheLauncherNamesADocument(t *testing.T) {
	kind := runtime.ResourceKindHostRenderStatus
	declared := runtime.ControllerRegistry{Observations: map[string]string{string(kind): "host"}}
	absent := filepath.Join(t.TempDir(), "absent.json")
	for configured, want := range map[string]bool{"": false, "example=" + absent: true} {
		controller := &Controller{Registry: New(runtime.Environment{RenderStatus: configured}, supplied(), &fakeHTTP{}), Declared: declared}
		inventory, err := controller.Inventory(t.Context(), runtime.SweepRead{Kinds: []runtime.ResourceKind{kind}})
		if err != nil {
			t.Fatal(err)
		}
		report := inventory[string(kind)]
		if report.Unconnected == want || !report.OK {
			t.Errorf("configured %q: %+v", configured, report)
		}
		if want && len(report.Records) != 1 {
			t.Errorf("a named document that is missing is one record: %+v", report.Records)
		}
	}
}
