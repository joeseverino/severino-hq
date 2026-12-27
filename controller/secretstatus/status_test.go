package secretstatus

import (
	"errors"
	"strings"
	"testing"
)

const healthy = `{"schema_version":1,` +
	`"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"},` +
	`"last_success":{"at":"2026-01-01T00:00:00Z","rendered_at":"2025-12-31T23:00:00Z",` +
	`"content_version":42,"attribute_version":3,` +
	`"counts":{"items_read":20,"connections":9,"app_variables":31,"identities":2,"signing_keys":1}},` +
	`"connect":{"read_at":"2026-01-01T00:00:00Z","version":"1.8.1","dependencies":[{"service":"sync","status":"ACTIVE"}]}}`

func TestDecodeIsStrict(t *testing.T) {
	attempt := func(body string) string { return `{"schema_version":1,"last_attempt":` + body + `}` }
	cases := map[string]string{
		"an unknown member":           `{"schema_version":1,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"},"vault":"x"}`,
		"another schema version":      `{"schema_version":2,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"}}`,
		"no schema version":           `{"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"}}`,
		"an outcome of its own":       attempt(`{"at":"2026-01-01T00:00:00Z","outcome":"fine"}`),
		"a failure in a sentence":     attempt(`{"at":"2026-01-01T00:00:00Z","outcome":"failed","failure":"Connect said no"}`),
		"a failed run with no class":  attempt(`{"at":"2026-01-01T00:00:00Z","outcome":"failed"}`),
		"a failure on a run that did": attempt(`{"at":"2026-01-01T00:00:00Z","outcome":"current","failure":"config"}`),
		"a dependency in a sentence": `{"schema_version":1,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"},` +
			`"connect":{"read_at":"2026-01-01T00:00:00Z","version":"1.8.1","dependencies":[{"service":"sync","status":"token needed"}]}}`,
		"more dependencies than a document names": `{"schema_version":1,"last_attempt":{"at":"2026-01-01T00:00:00Z","outcome":"current"},` +
			`"connect":{"read_at":"2026-01-01T00:00:00Z","version":"1.8.1","dependencies":[` +
			strings.TrimSuffix(strings.Repeat(`{"service":"sync","status":"ACTIVE"},`, MaxDependencies+1), ",") + `]}}`,
		"more bytes than a document holds": healthy + strings.Repeat(" ", MaxBytes),
	}
	for name, body := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := Decode([]byte(body)); !errors.Is(err, ErrInvalid) {
				t.Fatalf("got %v", err)
			}
		})
	}
}

func TestWordKeepsOnlyShortWords(t *testing.T) {
	for value, want := range map[string]string{
		"ACTIVE": "ACTIVE", "1.8.1": "1.8.1", "TOKEN_NEEDED": "TOKEN_NEEDED",
		"": Unreadable, "two words": Unreadable, "line\nbreak": Unreadable, strings.Repeat("a", 65): Unreadable,
	} {
		if got := Word(&value); got != want {
			t.Errorf("Word(%q) = %q", value, got)
		}
	}
	if Word(nil) != Unreadable {
		t.Error("an absent word is unreadable")
	}
}
